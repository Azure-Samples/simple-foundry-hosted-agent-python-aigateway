# Daily Repo Digest with AI Gateway

Build a daily GitHub repository digest with Microsoft Agent Framework and deploy it as a Microsoft Foundry Hosted Agent. AI Gateway handles all model calls and read-only GitHub MCP tools, with Microsoft Entra ID for runtime access.

In this quickstart, you:

- Deploy the agent, AI Gateway, model deployments, and a daily schedule.
- Invoke the hosted agent to summarize pull requests, issues, and workflow failures.
- Run the same agent locally and choose a different repository.

> [!TIP]
> Prefer .NET? Use the [.NET sample](https://github.com/Azure-Samples/simple-foundry-hosted-agent-dotnet-aigateway).

## Prerequisites

- Python 3.13+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
- [Azure Developer CLI 1.27.0+](https://learn.microsoft.com/en-us/azure/developer/azure-developer-cli/install-azd)
- [GitHub CLI](https://cli.github.com/), signed in to your GitHub account.
- [PowerShell 7](https://learn.microsoft.com/en-us/powershell/scripting/install/installing-powershell) on Windows or when using the PowerShell helpers.
- [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli), signed in, and an Azure subscription.

Install the Foundry extension for `azd`:

```bash
azd ext install microsoft.foundry
```

## 1. Clone and deploy the sample

Clone the repository and open its directory:

```bash
git clone https://github.com/Azure-Samples/simple-foundry-hosted-agent-python-aigateway
cd simple-foundry-hosted-agent-python-aigateway
```

Deploy the Azure resources and install the local dependencies:

```bash
azd up
uv sync
```

The gateway follows your selected region where supported. For new environments,
`northcentralus` maps to `westcentralus`, `westus` to `westus2`, and `japaneast`
to `eastus2`. Existing gateways keep their deployed region. Gateway monitoring
uses the selected region when Azure Monitor workspaces support it, otherwise
the gateway region. Foundry agent monitoring stays in the selected region.

If a region already has the subscription limit of five gateways, choose another
supported gateway region before retrying:

```bash
azd env set AI_GATEWAY_LOCATION westus3
azd up
```

Supported gateway regions are `eastus`, `eastus2`, `westus2`, `westus3`,
`westcentralus`, and `swedencentral`. An existing gateway cannot move regions;
use a new azd environment to deploy it elsewhere.

For pip instead of uv, create and activate a Python 3.13+ virtual environment,
then install the same supported dependencies:

```bash
python -m pip install "agent-framework-foundry-hosting>=1.0.0b261208" \
  "agent-framework-openai>=1.18.2" "azure-identity>=1.27.1" \
  "python-dotenv>=1.2.4" "tenacity>=9.2.1" "cryptography>=50.0.2" \
  "oauthlib>=4.0.1" "opentelemetry-api>=1.45.3" "opentelemetry-sdk>=1.45.3" \
  "openai>=3.63.0" "httpx>=0.29.0" "pydantic>=2.14.4" "uvicorn>=0.55.0"
```

The `postprovision` hook uses your active `gh` login for the upstream GitHub
tools. Set `GITHUB_MCP_GH_USER` to select an account when you have multiple
logins. The credential is stored only in AI Gateway's ToolServer; prefer a
read-only, repository-scoped token. See
[Tighten the GitHub credential to least privilege](IMPLEMENTATION_NOTES.md#tighten-the-github-credential-to-least-privilege).

## 2. Invoke the hosted agent

After `azd up` and all its hooks finish, request a digest:

```bash
azd ai agent invoke "Create a concise daily repo digest for microsoft/agent-framework."
```

The daily routine runs at 9 AM Pacific time. To run it immediately:

```bash
azd ai routine dispatch daily-repo-digest
```

## 3. Run the agent locally

Deployment generates `.env` from the selected azd environment. Start the agent:

```bash
uv run python main.py
```

With a pip environment activated, use `python main.py` instead.

In another terminal, open the console:

```bash
uv run chat.py
```

Or send a request to the local Responses endpoint:

```bash
curl -sS -X POST http://localhost:8088/responses \
  -H "Content-Type: application/json" \
  -d '{"input": "Create a concise daily repo digest for microsoft/agent-framework.", "stream": false}'
```

To refresh `.env` manually, use the helper for your platform:

```bash
./scripts/create-dev-env.sh --force
```

```powershell
pwsh ./scripts/create-dev-env.ps1 -Force
```

For pip, run `python chat.py` instead of `uv run chat.py`.

## 4. Choose a repository

```bash
azd env set GITHUB_REPOSITORY "owner/repo"
azd provision
```

The default is `microsoft/agent-framework`; change
`services.daily-repo-digest.action.input` in `azure.yaml` as well if the
scheduled routine should summarize a different repository.

## How it works

- [`repo_digest_agent.py`](repo_digest_agent.py) creates the agent, calls the
  AI Gateway model route, and uses Foundry Toolbox for GitHub MCP tools.
- [`github_mcp_middleware.py`](github_mcp_middleware.py) keeps tool arguments
  and GitHub results bounded.
- [`main.py`](main.py) hosts the Responses endpoint locally and in Foundry.
- AI Gateway is the hub in [`infra/ai-gateway/`](infra/ai-gateway/). The
  agent spoke in [`infra/foundry-agents/`](infra/foundry-agents/) has no model
  deployments or direct model-account access. The model spoke in
  [`infra/foundry-models/`](infra/foundry-models/) serves the models through
  AI Gateway, with failover from `gpt-6.1-sol` to `gpt-6-sol` to `gpt-5-mini`.

See [Implementation notes](IMPLEMENTATION_NOTES.md) for architecture, Entra RBAC,
direct gateway curl and PowerShell checks, smoke tests, credential boundaries,
configuration, and monitoring. See the [infrastructure guide](infra/README.md)
for deployment parameters and resource details.

## Clean up resources

Delete the resources for the selected azd environment and purge its
soft-deleted resources:

```bash
azd down --force --purge
```
