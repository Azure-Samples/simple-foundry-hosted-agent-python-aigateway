# Implementation Notes

These notes describe the public architecture, deployment contracts, security
boundaries, configuration, and validation steps for the sample.

## Runtime shape

This repository contains a Foundry Hosted Agent. It does not include an Azure
Functions application.

The hub-and-spoke architecture keeps all model inference and read-only GitHub
MCP traffic behind AI Gateway:

- **Hub (`infra/ai-gateway/`)**: The standalone AI Gateway
  (`Microsoft.ApiManagement/aigateways`) owns the model routes, policies,
  GitHub MCP ToolServer, and upstream GitHub credential.
- **Agent spoke (`infra/foundry-agents/`)**: The isolated Foundry project,
  ACR, Storage, and Hosted Agent runtime have no model deployments, direct
  backing-model credentials, or RBAC on the separate model account. The agent
  uses Foundry Toolbox for GitHub MCP, not direct upstream access.
- **Model spoke (`infra/foundry-models/`)**: A dedicated model-only Azure AI
  Services account (`allowProjectManagement: false`, `disableLocalAuth: true`)
  hosts `gpt-6.1-sol`, `gpt-6-sol`, and `gpt-5-mini`. Only the gateway's managed
  identity receives cross-resource runtime access through Foundry User RBAC.

- `main.py` starts an Agent Framework `ResponsesHostServer`.
- `repo_digest_agent.py` creates the agent, calls the AI Gateway model route,
  and connects to Foundry Toolbox.
- `github_mcp_middleware.py` bounds GitHub tool arguments and compacts results
  before the follow-up model call.
- `github_credential_validator.py` performs an advisory (non-blocking) check of
  the selected credential and warns when it is broader than a fine-grained,
  read-only, repository-scoped token.
- `toolbox.yaml` declares the Foundry Toolbox GitHub MCP source.
- `agent.yaml` describes the hosted agent.
- `azure.yaml` declares the Foundry project, hosted agent, scheduled routine,
  Bicep provider, and deployment hooks.
- `infra/main.bicep` is the subscription-scope deployment entry point.
- `infra/foundry-models/main.bicep` creates the model-serving Foundry account
  and deployments.
- `infra/foundry-agents/main.bicep` creates the agent project, storage,
  Container Registry, monitoring, connections, and RBAC.
- `infra/ai-gateway/main.bicep` creates AI Gateway,
  model provider, model registrations, alias-scoped runtime roles, and workspace-based
  Application Insights resource, and invokes
  `infra/foundry-agents/github-connection.bicep` in the agents resource group.
- `chat.py` is a local console client for the Responses endpoint.

The scheduled routine is named `daily-repo-digest`. It runs at 9 AM in the
configured timezone and asks the agent for a digest of
`microsoft/agent-framework`. The Responses API also supports interactive
requests.

## Request path

```mermaid
flowchart LR
  operator["Operator"]
  agent["Foundry Hosted Agent"]
  toolbox["Foundry Toolbox"]
  gateway["AI Gateway"]
  models["Foundry model deployments"]
  github["GitHub MCP server"]

  operator --> agent
  agent -->|"Entra ID and alias Models User"| gateway
  agent -->|"Entra identity"| toolbox
  toolbox -->|"project identity and server Tools User"| gateway
  gateway -->|"managed identity and Foundry User RBAC"| models
  gateway -->|"repository-scoped read-only credential"| github
```

Model requests use
`<gateway>/default/models/openai/v1/chat/completions` or the corresponding
Responses route. Tool requests use
`<gateway>/default/toolservers/github/mcp`.

The agent does not call a Foundry model endpoint directly. This keeps model
traffic behind AI Gateway policies. `FoundryChatClient` is intentionally not
used for model inference.

## Foundry Toolbox

The tool path is:

```text
Agent -> Foundry Toolbox -> AI Gateway -> GitHub MCP
```

`toolbox.yaml` declares one MCP source backed by the `aigw-github` project
connection. Bicep creates that `RemoteTool` / `ProjectManagedIdentity`
connection (`audience: https://ai.gateway.azure.com`). The postprovision hook
assigns AI Gateway Tools User on `workspaces/default/toolServers/github`
to the Foundry project managed identity and
creates `repo-digest-tools` through the Foundry data-plane API using that
connection; it no longer runs `azd ai connection create`. `FoundryToolbox`
authenticates the agent-to-Toolbox request with Entra identity.

The GitHub source sets `require_approval: "never"` because all three exposed
operations are read-only and the scheduled routine cannot pause for approval.
AI Gateway also injects:

- `X-MCP-Readonly: true`
- `X-MCP-Tools: list_pull_requests,list_issues,actions_list`
- `endpoints[].mode: failClosed`

Tool Search is not enabled. The agent has only three known tools and calls all
three in one parallel tool round, so discovery would add latency without
reducing the initial schema enough to help.

## GitHub credential boundary

The recommended GitHub backend credential is a fine-grained personal access
token or GitHub App installation token limited to the repository being
summarized, with read-only access for:

- Metadata
- Actions
- Contents
- Issues
- Pull requests

Avoid repository write, administration, organization administration, workflow
write, or classic `repo` scope where possible.

During postprovision, the hook obtains the credential from GitHub CLI. `GH_TOKEN`
can supply an ephemeral token for local or CI deployment. A dedicated GitHub
CLI account can be selected with `GITHUB_MCP_GH_USER`.

The active CLI login works for a quick test. A broader-than-recommended
credential triggers a warning, not a deployment failure. For production,
prefer a read-only, repository-scoped fine-grained token: an account-wide CLI
credential is stored in the cloud AI Gateway ToolServer. The
[least-privilege setup](#tighten-the-github-credential-to-least-privilege)
includes the portal settings needed to read a public repository you do not
own, including `microsoft/agent-framework`.

Before storing the credential in the ToolServer, the validator runs an advisory,
non-blocking check that:

1. Requires `GITHUB_REPOSITORY` to use `owner/repository` syntax.
2. Warns when the token is not a `github_pat_` fine-grained personal access
   token or a `ghs_` GitHub App installation access token, and links to the docs
   for creating one.
3. For fine-grained and installation tokens, calls the GitHub repository API and
   warns if it lacks read access or exposes `admin`, `maintain`, `push`, or
   `triage` repository permissions, and exercises the Contents, Issues, Pull
   requests, and Actions runs endpoints.

The check never blocks deployment; it only surfaces warnings. GitHub does not
return the complete selected-repository boundary or every granular write
permission through the coarse repository role flags, so for least privilege the
operator should still scope the token to only that repository with the
documented read-only permissions.

The GitHub credential is used only to configure the AI Gateway ToolServer. It
is not written to Bicep outputs, the azd environment, `.env`, or hosted-agent
environment variables. The target repository in the agent prompt is
configuration, not an authorization boundary.

## Tighten the GitHub credential to least privilege

If `azd up` prints a warning that the GitHub credential is a broad,
account-wide OAuth or classic token, provisioning still succeeds, but the
postprovision hook stores that credential in the cloud AI Gateway ToolServer.
Replace it with a fine-grained, repository-scoped, read-only token by following
both parts below: create the token in the GitHub portal, then re-apply it from
the command line.

> **Seeing `403 Forbidden` or empty MCP results for a public repo you do not
> own (for example `microsoft/agent-framework`)?** The token was applied, but it
> is being refused. Two common causes:
>
> - **Enterprise token-lifetime policy.** The repo owner's enterprise can cap
>   fine-grained token lifetimes. The **Microsoft Open Source** enterprise
>   forbids fine-grained tokens whose lifetime is **greater than 8 days** and
>   returns `403` on every call (the body names the enterprise and links to your
>   token's settings). Regenerate the token with an **expiration of 7 days or
>   less** (step 3 below).
> - **Missing public-repo scope.** A fine-grained token cannot read a repository
>   you do not own unless it is scoped with **Repository access -> Public
>   repositories (read-only)** (step 5 below). "Only select repositories" cannot
>   include a repo you do not administer, so it yields no read access.
>
> Confirm the exact reason by reading the response body:
>
> ```bash
> curl -sS -H "Authorization: Bearer $GH_TOKEN" \
>   -H "Accept: application/vnd.github+json" \
>   https://api.github.com/repos/microsoft/agent-framework
> ```

### 1. Create the token in the GitHub portal

1. Open <https://github.com/settings/personal-access-tokens/new>. This is
   **Settings -> Developer settings -> Personal access tokens -> Fine-grained
   tokens -> Generate new token**.
2. **Token name**: for example `foundry-ai-gateway-repo-digest`.
3. **Expiration**: choose the shortest window that fits your rotation policy. If
   the repository owner belongs to an enterprise that caps fine-grained token
   lifetimes, you must stay within that cap or every API call returns `403`. The
   **Microsoft Open Source** enterprise (which owns `microsoft/agent-framework`)
   forbids fine-grained tokens with a lifetime greater than **8 days**, so pick
   **7 days** for that and other Microsoft-owned public repositories.
4. **Resource owner**: select the account or organization that owns the
   repository being summarized. For a public repository you do not own, select
   your own account.
5. **Repository access**:
   - For a repository you own or administer, choose **Only select
     repositories** and pick that single repository.
   - For a public repository you do not own, choose **Public repositories
     (read-only)**. This grants the read-only `pull` permission with no
     repository-permission selection required; skip to step 7.
6. **Repository permissions** (only when you selected a specific repository) :
   set each of these to **Read-only** and leave everything else at **No
   access**:
   - Metadata (required; auto-selected)
   - Actions
   - Contents
   - Issues
   - Pull requests
7. Click **Generate token** and copy the `github_pat_...` value. You cannot view
   it again after leaving the page.

Avoid repository write, administration, organization administration, workflow
write, or classic `repo` scope.

### 2. Apply the token from the command line

Re-run provisioning with the fine-grained token exported as `GH_TOKEN`. The hook
prefers `GH_TOKEN` over the account-wide GitHub CLI login and writes the tighter
credential into the ToolServer.

macOS or Linux (bash):

```bash
read -rsp "Fine-grained GitHub token: " GH_TOKEN && echo
export GH_TOKEN
azd provision
```

macOS (zsh; the default macOS shell). The `read` prompt syntax differs from
bash: the prompt goes *inside* the variable spec as `VAR?prompt`, and `-p` must
not be used (in zsh `-p` reads from a coprocess, so no prompt appears). Paste
one line at a time so `read` does not consume the following lines as input:

```zsh
read -rs "GH_TOKEN?Fine-grained GitHub token: " && echo
export GH_TOKEN
azd provision
```

Shell-agnostic alternative (hidden entry, works in both bash and zsh):

```bash
export GH_TOKEN="$(python3 -c 'import getpass; print(getpass.getpass("Fine-grained GitHub token: "))')"
azd provision
```

Windows (PowerShell 7):

```powershell
$GH_TOKEN = Read-Host -Prompt "Fine-grained GitHub token" -AsSecureString
$env:GH_TOKEN = [System.Net.NetworkCredential]::new("", $GH_TOKEN).Password
azd provision
```

`azd up` also works in place of `azd provision`. A GitHub App installation
access token (`ghs_...`) is an equally accepted least-privilege credential.

### 3. Confirm the warning is gone

Re-running provisioning with the fine-grained token should print
`Using the active GitHub CLI login for GitHub MCP.` with no credential warning.
To check the token before provisioning:

```bash
GITHUB_MCP_TOKEN_TO_VALIDATE="$GH_TOKEN" \
  python3 github_credential_validator.py "$GITHUB_REPOSITORY"
```

A clean token prints that it has the required read access and no coarse write
role. GitHub does not return the complete selected-repository boundary or every
granular write permission through the coarse repository role flags, so the
advisory check cannot certify least privilege on its own; scoping the token in
the portal as above is what enforces it.

## AI Gateway Bicep contracts

The root deployment creates three resource groups:

- `foundryagents` for the Foundry project, agent hosting, storage, Container
  Registry, and hosted-agent monitoring.
- `foundrymodels` for the separate Foundry model account and deployments.
- `gateway` for the standalone AI Gateway, Gateway
  monitoring, model provider, model registrations, and model aliases.

Only the AI Gateway system identity receives runtime authorization on the
separate model account through its Foundry User assignment. The public Azure
role-definition ID used by the template is
`53ca6127-db72-4b80-b1b0-d745d6d5456d`.

The AI Gateway module and hooks use the `2026-11-01` GA ARM contracts:

- `Microsoft.ApiManagement/aigateways` with SKU `Standard`
- `Microsoft.ApiManagement/aigateways/workspaces`
- `Microsoft.ApiManagement/aigateways/workspaces/modelProviders`
- `Microsoft.ApiManagement/aigateways/workspaces/modelProviders/models`
- `Microsoft.ApiManagement/aigateways/workspaces/aliases`
- `Microsoft.ApiManagement/aigateways/workspaces/toolServers`
- `Microsoft.ApiManagement/aigateways/workspaces/telemetryExporters`

`Microsoft.ApiManagement/aigateways` is a hidden resource type in the Azure
Portal until the portal extension rollout completes. Check **Show hidden types**
in the resource group view to see it.

The predefined `workspaces/default` resource is the parent of every
workspace-scoped child. The postprovision hook waits for the workspace child
collection before configuring the GitHub ToolServer.

The gateway module receives the agents account and project names and managed
identity principal IDs from the Foundry module outputs, so it waits for project
provisioning. It assigns AI Gateway Models User
(`a6b68e3d-a1f0-4c60-8678-237c050cf4ea`) on the primary model alias to the
optional developer `principalId`,
and its nested connection module targets the agents resource group. The
connection target is `<gateway>/default/toolservers/github/mcp`, with
`authType: ProjectManagedIdentity` (`audience: https://ai.gateway.azure.com`),
`isSharedToAll: true`, and `metadata.type: custom_MCP`. Stable resource names
and incremental deployments allow repeated `azd up` runs to update the same
connection.

Both postprovision hooks inject the separate GitHub credential, deploy the
project's AI Gateway Tools User role
(`dce03f8d-857f-4e40-a90d-67770fa6ecd2`) at the GitHub tool-server scope after
that server exists, check the primary model route with a delegated Entra token,
and create the data-plane Toolbox if absent. Failed-resource recovery remains
in the lifecycle scripts. Neither the account identity nor the developer
receives tool-server access merely for owning or deploying the gateway.

Compilation and regression tests verify connection properties, exact runtime
role scopes, and absence of runtime key resources and retrieval. Live deployment
is needed to establish token acceptance, role propagation, and Toolbox behavior.

The postdeploy hook reads the deployed agent's `instance_identity.principal_id`
from `azd ai agent show --output json` and deploys
`infra/ai-gateway/agent-models-user-role.bicep`. That identity receives Models
User only on the primary alias. It is separate from the Foundry project identity,
which holds Tools User for the `aigw-github` remote-tool connection. Creating a
project role does not authorize an agent's own model requests.

### Native OpenTelemetry monitoring

AI Gateway monitoring is enabled by the root `enableMonitoring` parameter
(`ENABLE_MONITORING`, default `true`). The gateway's workspace-based Application
Insights component sets `AzureMonitorWorkspaceIngestionMode: Enabled`; Bicep
suppresses BCP037 for this preview property. The deployment exports
`AI_GATEWAY_APP_INSIGHTS_ID`, `AI_GATEWAY_LOG_ANALYTICS_WORKSPACE_ID`, and
`AI_GATEWAY_PRINCIPAL_ID` for the postprovision hook.

The hook registers `Microsoft.Monitor` when needed and polls the Application
Insights resource until its managed DCR/DCE and `IngestionEndpoint`,
`MetricsIngestionEndpoint`, `LogsIngestionEndpoint`, `TracesIngestionEndpoint`,
and `DefaultDataCollectionRuleResourceId` are populated. It grants the Gateway
system identity **Monitoring Metrics Publisher**
(`3913510d-42f4-4e42-8a64-420c390055eb`) at that generated DCR scope.

The role assignment must be created with a direct ARM role-assignment PUT from
the `azd` postprovision hook. The generated managed resource group has a deny
assignment that blocks creating this nested role assignment through ARM/Bicep.
The hook then configures
`Microsoft.ApiManagement/aigateways/{gatewayName}/workspaces/default/telemetryExporters/applicationInsights`
as `telemetryExporterType: OpenTelemetry`, with Application Insights OTLP signal
destinations as `{url: ...}` objects and `authentication.managedIdentity` audience
`https://monitor.azure.com`. Metrics
and logs are sufficient for portal dashboard eligibility; the service
may omit a supplied `tracesEndpoint` from exporter GET responses.

Exporter `telemetryExporterType` is immutable. When replacing an existing legacy
`applicationInsights` exporter, the hook deletes it before creating the native
OpenTelemetry exporter. Only the selected exporter configuration is supplied;
`applicationInsights` is not sent alongside `openTelemetry`. Do not restore an inline Bicep exporter: its endpoints
and DCR-scoped authorization are only available after Application Insights has
provisioned its managed resources.

The Foundry model provider uses:

- `modelProviderType: Foundry`
- The model account endpoint returned by Azure in `foundry.endpoint.url`
- Foundry account and deployment resource IDs
- Provider-level `authentication.managedIdentity`
- Token resource `https://cognitiveservices.azure.com/`

Each model registration includes:

- `/openai/v1/chat/completions`
- `/openai/v1/responses`
- The live `displayName` wire property
- `deployment.modelName` set to the Foundry deployment name from the final
  segment of the deployment resource ID

The GA contract infers the API format from supported endpoints. GitHub ToolServer
requests use `toolServerType: mcp`, `endpoints[].mcp.endpoint.url`,
`endpoints[].mode: failClosed`, and `endpoints[].authentication.headers` as
`{name, value}` entries. These are ARM request fields; the MCP protocol version,
Foundry ARM API versions, and model catalog versions are independent and unchanged.

Each catalog model has a per-minute `tokenLimit` policy keyed by `identity`,
scaled to 1,000 times its Foundry deployment capacity, a `costLimit` budget of
`$10.00` per month keyed by caller `identity` (`id: monthly-caller-budget`),
and a `contentSafety` policy with `Medium` thresholds for Hate, Self-Harm,
Sexual, and Violence. With the default deployment capacities, `gpt-latest` and
`gpt-6-sol` allow 20,000 tokens per minute per caller identity, while
`gpt-mini-latest` allows 200,000. The GitHub MCP ToolServer also has a
`contentSafety` policy with `Medium` thresholds for Hate, Self-Harm, Sexual,
and Violence; the
postprovision credential PUT preserves that policy. The alias `gpt-latest`
routes through a three-tier failover chain: `gpt-6.1-sol` at
priority 0, `gpt-6-sol` at priority 1, and `gpt-5-mini` at priority 2. Each
backend explicitly sets a weight of 100; aliases can instead place multiple
backends at the same priority with relative weights for traffic splitting. The
separate `gpt-mini-latest` alias addresses the mini deployment directly. Each
alias backend points to the gateway child model resource ID, while the client
sends the alias name as the OpenAI `model`.

## Regions and model defaults

The default split is:

- Foundry, storage, Container Registry, and monitoring: `eastus2`
- AI Gateway: `eastus2`

The Foundry region allowlist is:

- `eastus`
- `eastus2`
- `westus`
- `northcentralus`
- `swedencentral`
- `japaneast`

The AI Gateway region allowlist is:

- `westus2`
- `westus3`
- `eastus`
- `westcentralus`
- `swedencentral`
- `eastus2`

For new environments, the gateway uses the selected Foundry region when it is
`eastus`, `eastus2`, or `swedencentral`. Otherwise `northcentralus` maps to
`westcentralus`, `westus` to `westus2`, and `japaneast` to `eastus2`.
`azd env set AI_GATEWAY_LOCATION <region>` overrides that mapping. The
preprovision lifecycle hook saves an existing gateway's deployed region when
no override is set, preserving older environments that used `eastus2`.
The hook checks the five-gateway regional subscription limit before creating
a gateway. If the limit is reached, select another supported region and rerun
`azd up`. Existing gateways cannot move regions; use a new environment instead.

Gateway Application Insights enables Azure Monitor workspace ingestion for
native OTLP metrics, logs, and traces. Its managed `Microsoft.Monitor/accounts`
resource does not support `northcentralus`. Gateway Application Insights and
Log Analytics stay in the selected region when supported, otherwise they use
the gateway region (or `centralus` if neither region is supported). This keeps
monitoring locations unchanged in existing supported regions. Foundry agent
Application Insights uses Log Analytics ingestion and stays in the selected
Foundry region, including `northcentralus`.
When monitoring falls back to another region, its default resource names include
that region. This lets a failed `northcentralus` deployment retry without moving
the Log Analytics workspace already created there. Existing supported-region
names stay unchanged. Explicit monitoring names are honored; if they refer to
resources in an unsupported region, choose new names before retrying. The
template does not delete resources left by an earlier failed deployment.

The model defaults use Global Standard deployments:

| Purpose | Foundry deployment / Gateway alias | Backing model | Version | SKU | Capacity |
| --- | --- | --- | --- | --- | --- |
| Primary | `gpt-latest` | `gpt-6.1-sol` | `2026-09-29` | `GlobalStandard` | 20 |
| Secondary failover | `gpt-6-sol` | `gpt-6-sol` | `2026-09-22` | `GlobalStandard` | 20 |
| Mini safety net | `gpt-mini-latest` | `gpt-5-mini` | `2025-08-07` | `GlobalStandard` | 200 |

If the primary deployment is unavailable or its quota is exhausted, AI Gateway
automatically tries `gpt-6-sol` in a separate quota pool, then the higher-
capacity `gpt-5-mini` deployment. If a model/version is unavailable in the
selected region, override its corresponding name and version parameters with a
supported catalog deployment and keep the remaining fallback tiers configured.

Global Standard deployment capacity is provisioned on the Foundry model
account. Mini capacity 200 accommodates requests from the GitHub Copilot app,
also called ghapp, when built-in tool definitions make the prompt substantially
larger.

The agent caps each response at 2,048 output tokens. Azure quota evaluation
uses an estimate based on the prompt and requested maximum output, so this cap
reduces avoidable reservation pressure on the follow-up call after MCP tool
execution.

## Runtime authentication

All gateway runtime calls use `Authorization: Bearer` with Microsoft Entra ID.
Hosted identities request `https://ai.gateway.azure.com/.default`. Local runs
explicitly invoke `az account get-access-token --scope
https://ai.gateway.azure.com/Data.All`, cache the token in memory, and refresh
before expiry. AzureCliCredential must not translate Data.All into a resource
argument. Token acquisition failures stop the request without changing identity
or falling back to a key.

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

The deployment creates no gateway runtime keys and persists no gateway tokens.
The backing Foundry account has local authentication disabled, and provisioning
does not retrieve its keys. The runtime fails if its endpoint or credential is
unavailable; it has no direct Foundry fallback.

### Call the model alias directly

After deployment, call the default alias with a delegated Entra token:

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

PowerShell equivalent, parsing JSON rather than passing a query through
Windows `az.cmd`:

```powershell
$gatewayEndpoint = azd env get-value AZURE_AI_GATEWAY_ENDPOINT
$token = (az account get-access-token `
  --scope https://ai.gateway.azure.com/Data.All -o json | ConvertFrom-Json).accessToken
if ($LASTEXITCODE -ne 0) { throw "Could not obtain an AI Gateway token." }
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
it is needed; this sample provides no key authentication path. The separate
GitHub credential is used only by the gateway to reach the upstream MCP server.

## AI Gateway deletion lifecycle

If Azure leaves a failed AI Gateway after an activation or managed-identity
conflict, rerun `azd up`. The preprovision hook deletes only the terminal-Failed
`Microsoft.ApiManagement/aigateways` resource tagged for the current azd
environment and waits for identity cleanup. `azd down` performs the same
bounded settle process in its postdown hook. If the bound expires, follow the
exact retry guidance printed by the hook rather than relying on name
availability alone.

AI Gateway deletion has a live resource phase and an identity cleanup interval.
The standalone `aigateways` resource does not use the APIM `service` deleted
services endpoint. Name availability alone does not prove that identity cleanup
has completed.

`azure.yaml` invokes the lifecycle scripts in two paths:

- Preprovision preserves a succeeded Gateway and removes only a terminal
  failed Gateway that matches the current azd environment ownership markers.
- Postdown completes the explicit teardown, waits for the live resource to
  disappear, and waits for identity cleanup.

The scripts use bounded exponential polling. Defaults are:

- Initial interval: 5 seconds
- Maximum interval: 30 seconds
- Identity quiet window: 180 seconds
- Total operation bound: 900 seconds

Tests can override these values with:

- `APIM_LIFECYCLE_POLL_INITIAL_SECONDS`
- `APIM_LIFECYCLE_POLL_MAX_SECONDS`
- `APIM_LIFECYCLE_IDENTITY_SETTLE_SECONDS`
- `APIM_LIFECYCLE_OPERATION_TIMEOUT_SECONDS`

The nonsecret `.azure/<environment>/apim-lifecycle.state` marker contains only
environment and resource identity, location, lifecycle state, time, and a
deployment or resource failure identifier.

## Hosted-agent image and monitoring

The hosted agent uses `language: docker` and `docker.remoteBuild: true`. The
Foundry module creates a Premium Container Registry with admin credentials
disabled, grants the Foundry project identity `AcrPull`, and creates a
project-scoped managed-identity Container Registry connection.

The developer running a remote build needs Container Registry Tasks
Contributor or an inherited broader role on the registry.

The agent and Gateway use separate Log Analytics workspaces and workspace-based
Application Insights components. Gateway payload capture is disabled. Each
platform boundary owns its telemetry.

## Environment variables

The azd environment contains deployment metadata. Do not distribute its
`.azure/<environment>/.env` file.

`azd up` and `azd provision` automatically generate the smaller local `.env`
file from the active azd environment. To create it manually, use:

```bash
./scripts/create-dev-env.sh
```

or:

```powershell
pwsh ./scripts/create-dev-env.ps1
```

To refresh an existing file, use `./scripts/create-dev-env.sh --force` or
`pwsh ./scripts/create-dev-env.ps1 -Force`. The scripts otherwise refuse to
overwrite `.env`, restrict the file to the current user, and do not print tokens.

The local file contains:

```bash
AZURE_AI_GATEWAY_ENDPOINT="https://<gateway-host-name>/"
AZURE_AI_GATEWAY_MODEL="gpt-latest"
AZURE_AI_GATEWAY_MINI_MODEL="gpt-mini-latest"

TOOLBOX_ENDPOINT="https://<foundry-toolbox-endpoint>"
TOOLBOX_NAME="repo-digest-tools"

GITHUB_REPOSITORY="<owner>/<repository>"
```

For direct local execution, `main.py` disables only Microsoft OpenTelemetry SDK
self-telemetry when the Foundry hosting marker is absent. Hosted observability
remains enabled in Foundry.

## Validation

### Container smoke test

Build the image and run the zero-auth smoke test:

```bash
docker build -t daily-repo-digest .
python tests/container_smoke.py --image daily-repo-digest
```

The test starts separate containers for local and hosted mode, checks readiness,
and exercises streaming and non-streaming Responses requests against mock
AI Gateway and Foundry Toolbox services. Hosted mode sets
`FOUNDRY_HOSTING_ENVIRONMENT=hosted` and
`FOUNDRY_PROJECT_ENDPOINT=https://example.services.ai.azure.com/api/projects/test`
to exercise the real AgentServer startup path. Hosted requests use `store=false`
because Foundry persistence is outside the offline mocks; local mode also
checks `store=true`. The hosted test supplies synthetic platform session, user,
and call IDs. Foundry supplies these identities in production; do not add them
to the agent's `.env`.

### Deployed-agent smoke test

With an existing Azure login and selected azd environment, verify the deployed
agent without redeploying, or optionally deploy first:

```bash
bash tests/test-azd-smoke.sh
bash tests/test-azd-smoke.sh --deploy
# Or provision and deploy first:
bash tests/test-azd-smoke.sh --up
```

### Local checks

Run:

```bash
git diff --check
uv sync --frozen
uv run python -m compileall -q .
uv run python -m unittest discover -s tests
bash tests/test-apim-lifecycle.sh
bash tests/test-ai-gateway-model-registration.sh
az bicep build --file infra/foundry-agents/main.bicep
az bicep build --file infra/ai-gateway/main.bicep
az bicep build --file infra/foundry-models/main.bicep
az bicep build --file infra/main.bicep
docker build .
```

## Clean up resources

Delete the resources for the selected azd environment and purge its
soft-deleted resources:

```bash
azd down --force --purge
```

Confirm that the environment's resource groups are gone and its Foundry accounts
are absent from `az cognitiveservices account list-deleted`. Purge only accounts
created for that environment.
