#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
subscription_id="$(azd env get-value AZURE_SUBSCRIPTION_ID)"
resource_group="$(azd env get-value AI_GATEWAY_RESOURCE_GROUP)"
gateway_name="$(azd env get-value AI_GATEWAY_NAME)"
alias_resource_name="$(azd env get-value AI_GATEWAY_DEFAULT_MODEL_ALIAS_RESOURCE_NAME)"
agent_principal_id="$(azd ai agent show --output json | python3 -c '
import json, sys
identity = json.load(sys.stdin).get("instance_identity")
principal = identity.get("principal_id") if isinstance(identity, dict) else None
if not isinstance(principal, str) or not principal.strip():
    raise SystemExit("The deployed agent has no instance identity; runtime RBAC was not assigned.")
print(principal)
')"

az deployment group create --subscription "$subscription_id" \
  --resource-group "$resource_group" --name gateway-agent-models-user \
  --template-file "$repo_root/infra/ai-gateway/agent-models-user-role.bicep" \
  --parameters gatewayName="$gateway_name" aliasResourceName="$alias_resource_name" \
    agentPrincipalId="$agent_principal_id" -o none
echo "Granted the hosted agent Models User on its configured alias. Allow time for role propagation before invoking it."
