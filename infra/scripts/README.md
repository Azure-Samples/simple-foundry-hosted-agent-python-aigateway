# Infrastructure scripts

The scripts provide azd lifecycle hooks for safely recovering the AI Gateway
and finishing setup that requires a local GitHub credential. `azure.yaml`
invokes the matching PowerShell scripts on Windows and Bash scripts on POSIX.
Run the commands in this README from the `infra/scripts/` directory.

PowerShell scripts read Azure CLI JSON and filter it in PowerShell. This avoids
passing quoted property names and query operators through the Windows
`az.cmd` wrapper, which can strip quotes or interpret operators as commands.

## Gateway lifecycle

[`manage-ai-gateway-lifecycle.sh`](manage-ai-gateway-lifecycle.sh) and
[`manage-ai-gateway-lifecycle.ps1`](manage-ai-gateway-lifecycle.ps1) have two
modes:

- `prepare` is used before provisioning. It only recovers an environment-owned
  AI Gateway in a terminal failed state and waits for its managed-identity
  cleanup.
- `cleanup` completes an explicit teardown/recovery operation and waits for the
  Gateway resource and identity cleanup. The azd `postdown` hook invokes this
  after `azd down`.

Standalone usage:

```bash
bash ./manage-ai-gateway-lifecycle.sh prepare
bash ./manage-ai-gateway-lifecycle.sh cleanup
```

On Windows, use `./manage-ai-gateway-lifecycle.ps1 prepare` or
`./manage-ai-gateway-lifecycle.ps1 cleanup`. Polling intervals and the overall
bound can be adjusted with
`APIM_LIFECYCLE_POLL_INITIAL_SECONDS`,
`APIM_LIFECYCLE_POLL_MAX_SECONDS`,
`APIM_LIFECYCLE_IDENTITY_SETTLE_SECONDS`, and
`APIM_LIFECYCLE_OPERATION_TIMEOUT_SECONDS`.

## Postprovision Gateway configuration

[`configure-ai-gateway.sh`](configure-ai-gateway.sh) and
[`configure-ai-gateway.ps1`](configure-ai-gateway.ps1) have two uses:

- The `--prepare-bicep` mode runs lifecycle `prepare` and prepares the Gateway
  role assignment before Bicep provisioning. `azure.yaml` calls this from its
  preprovision hook.
- The default mode runs after provisioning. It registers the read-only GitHub
  MCP endpoint as the Gateway `toolServers/github`, grants the project identity
  AI Gateway Tools User only on that server, uses the Bicep-created
  `aigw-github` managed-identity connection, and creates
  the Foundry Toolbox `repo-digest-tools`.

`azd provision` runs these hooks automatically; azd finds the repository's
`../../azure.yaml` when invoked from `infra/scripts/`. To run the postprovision
step manually after deploying the resources:

```bash
bash ./configure-ai-gateway.sh
```

Use `./configure-ai-gateway.ps1` on Windows. The configuration
step needs Azure CLI and azd access to the deployment, a GitHub CLI login
(`gh auth login`) or `GH_TOKEN`, and the provisioned Gateway, Foundry project,
and endpoint settings in the azd environment. The script verifies the Gateway
model route using a delegated token acquired with
`az account get-access-token --scope https://ai.gateway.azure.com/Data.All`
before creating the Toolbox connection. The developer needs AI Gateway Models
User on the called alias; management access alone is insufficient. Neither
hook retrieves or stores a gateway runtime key.
It does not print or store the GitHub credential in Bicep outputs.

## Hosted-agent runtime permission

The postdeploy hook runs `configure-hosted-agent-rbac.sh` or
`configure-hosted-agent-rbac.ps1`. It reads `instance_identity.principal_id`
from `azd ai agent show --output json`, then grants AI Gateway Models User only
on the configured primary alias through `agent-models-user-role.bicep`.
Deployment must finish before this identity exists. The hook fails if the
identity is missing; it does not substitute the project identity or broaden
the role scope. Allow time for role propagation before invoking the agent.
