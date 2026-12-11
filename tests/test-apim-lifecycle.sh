#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
lifecycle_script="$repo_root/infra/scripts/manage-ai-gateway-lifecycle.sh"
powershell_script="$repo_root/infra/scripts/manage-ai-gateway-lifecycle.ps1"
temp_root="$(mktemp -d)"
trap 'result=$?; if [ "$result" -ne 0 ]; then cat "${output_file:-/dev/null}" "${error_file:-/dev/null}" >&2; fi; rm -rf "$temp_root"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

assert_contains() {
  local file="$1"
  local expected="$2"
  grep -Fq "$expected" "$file" ||
    fail "expected '$expected' in $file"
}

assert_not_contains() {
  local file="$1"
  local unexpected="$2"
  if grep -Fq "$unexpected" "$file"; then
    fail "did not expect '$unexpected' in $file"
  fi
}

assert_error_contains() {
  local normalized
  normalized="$(sed -E 's/^[[:space:]]*\| ?//' "$1" | tr '\r\n' '  ' | tr -s '[:space:]')"
  [[ "$normalized" == *"$2"* ]] || fail "expected '$2' in $1"
}

assert_file_value() {
  local file="$1"
  local expected="$2"
  local actual=""
  [ -f "$file" ] && actual="$(cat "$file")"
  [ "$actual" = "$expected" ] ||
    fail "expected $file to contain '$expected', found '$actual'"
}

stub_bin="$temp_root/bin"
mkdir -p "$stub_bin"

cat > "$stub_bin/azd" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
if [ "${1:-}" = "env" ] && [ "${2:-}" = "get-value" ]; then
  case "${3:-}" in
    AZURE_ENV_NAME) printf '%s' "${STUB_ENVIRONMENT_NAME:-tues}" ;;
    AZURE_SUBSCRIPTION_ID) printf '%s' "${STUB_SUBSCRIPTION_ID:-00000000-0000-0000-0000-000000000001}" ;;
    AI_GATEWAY_RESOURCE_GROUP)
      [ "${STUB_NO_GATEWAY_VALUES:-0}" = "0" ] || exit 1
      printf '%s' "${STUB_RESOURCE_GROUP:-rg-tues-abc12345-gateway}"
      ;;
    AI_GATEWAY_NAME)
      [ "${STUB_NO_GATEWAY_VALUES:-0}" = "0" ] || exit 1
      printf '%s' "${STUB_GATEWAY_NAME:-aigw-abc12345}"
      ;;
    AI_GATEWAY_LOCATION) printf '%s' "${STUB_CONFIGURED_LOCATION-eastus2}" ;;
    AZURE_LOCATION) printf '%s' "${STUB_AZURE_LOCATION:-eastus2}" ;;
    *) exit 1 ;;
  esac
  exit 0
fi
if [ "${1:-} ${2:-} ${3:-}" = "env set AI_GATEWAY_LOCATION" ]; then
  [ "${STUB_ENV_SET_FAILURE:-0}" = "0" ] || exit 1
  printf '%s' "$4" > "$STUB_STATE_DIR/preserved_location"
  exit 0
fi
exit 1
STUB

cat > "$stub_bin/az" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail

state_dir="${STUB_STATE_DIR:?}"
subscription_id="${STUB_SUBSCRIPTION_ID:-00000000-0000-0000-0000-000000000001}"
environment_name="${STUB_ENVIRONMENT_NAME:-tues}"
resource_group="${STUB_RESOURCE_GROUP:-rg-tues-abc12345-gateway}"
gateway_name="${STUB_GATEWAY_NAME:-aigw-abc12345}"
location="${STUB_GATEWAY_LOCATION:-eastus2}"
output_format=""
previous=""
for argument in "$@"; do
  if [ "$previous" = "-o" ]; then output_format="$argument"; fi
  if [ "${STUB_DISALLOW_AZ_QUERY:-0}" = "1" ] && [ "$argument" = "--query" ]; then
    echo "PowerShell must parse Azure CLI JSON instead of passing JMESPath through az.cmd." >&2
    exit 2
  fi
  previous="$argument"
done
if [ "${STUB_REQUIRE_AZ_CMD:-0}" = "1" ]; then
  [ "${STUB_AZ_CMD:-0}" = "1" ] || { echo "az.cmd wrapper was bypassed" >&2; exit 2; }
  printf 'called\n' >> "$state_dir/az-cmd-calls"
fi

read_state() {
  local file="$state_dir/$1"
  local default="$2"
  if [ -f "$file" ]; then
    cat "$file"
  else
    printf '%s' "$default"
  fi
}

increment() {
  local file="$state_dir/$1"
  local value
  value="$(read_state "$1" 0)"
  printf '%s' $((value + 1)) > "$file"
}

if [ "${1:-}" = "account" ] && [ "${2:-}" = "show" ]; then
  [ "${STUB_ACCOUNT_UNAVAILABLE:-0}" = "0" ] || exit 1
  if [ "$output_format" = "json" ]; then
    printf '{"id":"%s"}\n' "$subscription_id"
  else
    printf '%s\n' "$subscription_id"
  fi
  exit 0
fi

if [ "${1:-}" = "resource" ] && [ "${2:-}" = "list" ]; then
  [ "${STUB_RESOURCE_LIST_FAILURE:-0}" = "0" ] || exit 1
  if [[ "$*" == *"length("* ]]; then
    printf '%s' "${STUB_REGIONAL_COUNT:-0}"
    printf '%s' "$*" > "$state_dir/capacity_query"
    exit 0
  fi
  if [ "$output_format" = "json" ]; then
    printf '[{"name":"unrelated","sku":{"name":"Standard"},"tags":{"azd-env-name":"another-environment"}},{"name":"wrong-sku","sku":{"name":"Premium"},"tags":{"azd-env-name":"%s"}}' "$environment_name"
    if [ "$(read_state live 0)" = "1" ] && [ "${STUB_DISCOVERY_ENABLED:-0}" = "1" ]; then
      printf ',{"name":"%s","resourceGroup":"%s","location":"%s","sku":{"name":"%s"},"tags":{"azd-env-name":"%s"}}' \
        "$gateway_name" "$resource_group" "$location" "$(read_state sku Standard)" "$(read_state owner "$environment_name")"
    fi
    for ((i=0; i<${STUB_REGIONAL_COUNT:-0}; i++)); do
      printf ',{"name":"other-%s","location":"%s"}' "$i" "${STUB_CAPACITY_LOCATION:-eastus2}"
    done
    printf ']\n'
    exit 0
  fi
  if [ "$(read_state live 0)" = "1" ] && [ "${STUB_DISCOVERY_ENABLED:-0}" = "1" ]; then
    printf '%s\t%s\t%s\n' "$gateway_name" "$resource_group" "$location"
  fi
  exit 0
fi

if [ "${1:-}" = "deployment" ] && [ "${2:-}" = "sub" ] && [ "${3:-}" = "list" ]; then
  if [ -n "${STUB_FAILED_DEPLOYMENT:-}" ]; then
    if [ "$output_format" = "json" ]; then
      printf '[{"name":"%s","properties":{"provisioningState":"Failed","timestamp":"2026-12-10T00:00:00Z"}}]\n' "$STUB_FAILED_DEPLOYMENT"
    else
      printf '%s\n' "$STUB_FAILED_DEPLOYMENT"
    fi
  elif [ "$output_format" = "json" ]; then
    printf '[]\n'
  fi
  exit 0
fi

if [ "${1:-}" = "deployment" ] && [ "${2:-}" = "operation" ] && [ "${3:-}" = "sub" ]; then
  [ "${STUB_OPERATION_FAILURE:-0}" = "0" ] || exit 1
  if [ -n "${STUB_FAILED_DEPLOYMENT:-}" ]; then
    if [ "${STUB_NESTED_FAILURE:-0}" = "1" ]; then
      target="/subscriptions/$subscription_id/resourceGroups/$resource_group/providers/Microsoft.Resources/deployments/ai-gateway-test"
    else
      target="/subscriptions/$subscription_id/resourceGroups/$resource_group/providers/Microsoft.ApiManagement/aigateways/$gateway_name"
    fi
    if [ "$output_format" = "json" ]; then
      printf '[{"properties":{"statusMessage":{"error":{"code":"FailedIdentityOperation"}},"targetResource":{"id":"%s"}}}]\n' "$target"
    else
      printf '%s\n' "$target"
    fi
  elif [ "$output_format" = "json" ]; then
    printf '[]\n'
  fi
  exit 0
fi

if [ "${1:-}" = "deployment" ] && [ "${2:-}" = "operation" ] && [ "${3:-}" = "group" ]; then
  target="/subscriptions/$subscription_id/resourceGroups/$resource_group/providers/Microsoft.ApiManagement/aigateways/$gateway_name"
  if [ "$output_format" = "json" ]; then
    printf '[{"properties":{"statusMessage":"ActivationFailed","targetResource":{"id":"%s"}}}]\n' "$target"
  else
    printf '%s\n' "$target"
  fi
  exit 0
fi

if [ "${1:-}" = "group" ] && [ "${2:-}" = "show" ]; then
  if [ "$output_format" = "json" ]; then
    printf '{"tags":{"azd-env-name":"%s"}}\n' "${STUB_GROUP_OWNER:-$environment_name}"
  else
    printf '%s\n' "${STUB_GROUP_OWNER:-$environment_name}"
  fi
  exit 0
fi

if [ "${1:-}" != "rest" ]; then
  echo "unsupported az command: $*" >&2
  exit 2
fi

method=""
uri=""
query=""
shift
while [ "$#" -gt 0 ]; do
  case "$1" in
    --method) method="$2"; shift 2 ;;
    --uri) uri="$2"; shift 2 ;;
    --query) query="$2"; shift 2 ;;
    -o) shift 2 ;;
    *) shift ;;
  esac
done

case "$uri" in
  *"/resourceGroups/${resource_group}/providers/Microsoft.ApiManagement/aigateways/${gateway_name}?"*)
    if [[ "$uri" != *"?api-version=2026-11-01" ]]; then
      echo "AI Gateway lifecycle requests must use the GA ARM API." >&2
      exit 2
    fi
    if [ "$method" = "get" ]; then
      if [ "$(read_state live 0)" != "1" ]; then
        echo "Status Code: 404 ResourceNotFound" >&2
        exit 1
      fi
      if [ -n "$query" ] || [ "$output_format" = "json" ]; then
        if [ "$output_format" = "json" ]; then
          printf '{"properties":{"provisioningState":"%s","targetProvisioningState":"%s"},"sku":{"name":"%s"},"tags":{"azd-env-name":"%s"},"location":"%s"}\n' \
            "$(read_state provisioning_state Succeeded)" "$(read_state target_state null)" \
            "$(read_state sku Standard)" "$(read_state owner "$environment_name")" "$location"
        else
          printf '%s|%s|%s|%s|%s\n' \
            "$(read_state provisioning_state Succeeded)" \
            "$(read_state sku Standard)" \
            "$(read_state owner "$environment_name")" \
            "$location" \
            "$(read_state target_state null)"
        fi
        if [ "$(read_state target_state null)" = "Deleting" ] &&
          [ "${STUB_TRANSIENT_DELETE:-0}" = "1" ]; then
          printf '0' > "$state_dir/live"
        fi
      fi
      exit 0
    fi
    if [ "$method" = "delete" ]; then
      if [ "${STUB_TRANSIENT_DELETE:-0}" = "1" ]; then
        printf 'Succeeded' > "$state_dir/provisioning_state"
        printf 'Deleting' > "$state_dir/target_state"
      else
        printf '0' > "$state_dir/live"
      fi
      increment delete_count
      exit 0
    fi
    ;;
esac

echo "unsupported az rest call: $method $uri" >&2
exit 2
STUB

chmod +x "$stub_bin/az" "$stub_bin/azd"

windows_cmd=0
case "$(uname -s)" in
  MINGW* | MSYS* | CYGWIN*)
    windows_cmd=1
    for command in az azd; do
      cat > "$stub_bin/$command.cmd" <<'STUB'
@echo off
set STUB_AZ_CMD=1
bash "%~dp0%~n0" %*
exit /b %errorlevel%
STUB
    done
    ;;
esac

new_case() {
  local name="$1"
  case_dir="$temp_root/$test_shell-$name"
  mkdir -p "$case_dir"
  printf '0' > "$case_dir/live"
  printf 'Standard' > "$case_dir/sku"
  printf 'tues' > "$case_dir/owner"
  printf 'Succeeded' > "$case_dir/provisioning_state"
  output_file="$case_dir/output"
  error_file="$case_dir/error"
  marker_file="$case_dir/apim-lifecycle.state"
}

run_lifecycle() {
  env \
    PATH="$stub_bin:$PATH" \
    NO_COLOR=1 \
    STUB_STATE_DIR="$case_dir" \
    STUB_DISALLOW_AZ_QUERY="$disallow_az_query" \
    STUB_REQUIRE_AZ_CMD="$require_az_cmd" \
    AZURE_ENV_NAME=tues \
    AZURE_SUBSCRIPTION_ID=00000000-0000-0000-0000-000000000001 \
    AI_GATEWAY_RESOURCE_GROUP=rg-tues-abc12345-gateway \
    AI_GATEWAY_NAME=aigw-abc12345 \
    AI_GATEWAY_LOCATION="${TEST_GATEWAY_LOCATION-eastus2}" \
    APIM_LIFECYCLE_STATE_FILE="$marker_file" \
    APIM_LIFECYCLE_POLL_INITIAL_SECONDS=0 \
    APIM_LIFECYCLE_POLL_MAX_SECONDS=0 \
    APIM_LIFECYCLE_IDENTITY_SETTLE_SECONDS="${TEST_SETTLE_SECONDS:-0}" \
    APIM_LIFECYCLE_OPERATION_TIMEOUT_SECONDS="${TEST_TIMEOUT_SECONDS:-2}" \
    "${lifecycle_command[@]}" "$1" >"$output_file" 2>"$error_file"
}

run_lifecycle_without_gateway_values() {
  env \
    PATH="$stub_bin:$PATH" \
    NO_COLOR=1 \
    STUB_STATE_DIR="$case_dir" \
    STUB_DISALLOW_AZ_QUERY="$disallow_az_query" \
    STUB_REQUIRE_AZ_CMD="$require_az_cmd" \
    STUB_NO_GATEWAY_VALUES=1 \
    STUB_DISCOVERY_ENABLED="${STUB_DISCOVERY_ENABLED:-0}" \
    STUB_FAILED_DEPLOYMENT="${STUB_FAILED_DEPLOYMENT:-}" \
    STUB_NESTED_FAILURE="${STUB_NESTED_FAILURE:-0}" \
    STUB_GROUP_OWNER="${STUB_GROUP_OWNER:-tues}" \
    AZURE_ENV_NAME=tues \
    AZURE_SUBSCRIPTION_ID=00000000-0000-0000-0000-000000000001 \
    AI_GATEWAY_RESOURCE_GROUP= \
    AI_GATEWAY_NAME= \
    AI_GATEWAY_LOCATION="${TEST_GATEWAY_LOCATION-eastus2}" \
    APIM_LIFECYCLE_STATE_FILE="$marker_file" \
    APIM_LIFECYCLE_POLL_INITIAL_SECONDS=0 \
    APIM_LIFECYCLE_POLL_MAX_SECONDS=0 \
    APIM_LIFECYCLE_IDENTITY_SETTLE_SECONDS=0 \
    APIM_LIFECYCLE_OPERATION_TIMEOUT_SECONDS=2 \
    "${lifecycle_command[@]}" "$1" >"$output_file" 2>"$error_file"
}

command -v pwsh >/dev/null || fail "PowerShell 7 is required for lifecycle parity tests"
for test_shell in bash powershell; do
  disallow_az_query=0
  require_az_cmd=0
  lifecycle_command=("$lifecycle_script")
  if [ "$test_shell" = "powershell" ]; then
    lifecycle_command=(pwsh -NoLogo -NoProfile -File "$powershell_script")
    disallow_az_query=1
    require_az_cmd="$windows_cmd"
  fi

new_case fresh-environment
run_lifecycle_without_gateway_values prepare
[ ! -f "$marker_file" ] || fail "fresh environment created a lifecycle marker"
assert_contains "$output_file" "no lifecycle cleanup is needed"

new_case healthy-preserved
printf '1' > "$case_dir/live"
STUB_ACCOUNT_UNAVAILABLE=1 run_lifecycle prepare
assert_file_value "$case_dir/live" 1
[ ! -f "$case_dir/delete_count" ] || fail "healthy gateway was deleted"
assert_contains "$output_file" "Preserving healthy environment-owned AI Gateway"

for foundry_location in westus japaneast northcentralus; do
new_case "preserve-legacy-$foundry_location"
printf '1' > "$case_dir/live"
TEST_GATEWAY_LOCATION= STUB_CONFIGURED_LOCATION= STUB_AZURE_LOCATION="$foundry_location" run_lifecycle prepare
assert_file_value "$case_dir/preserved_location" eastus2
[ ! -f "$case_dir/delete_count" ] || fail "legacy gateway was deleted"
done

new_case preserve-discovered-location
printf '1' > "$case_dir/live"
TEST_GATEWAY_LOCATION= STUB_CONFIGURED_LOCATION= STUB_GATEWAY_LOCATION=westus2 STUB_DISCOVERY_ENABLED=1 run_lifecycle_without_gateway_values prepare
assert_file_value "$case_dir/preserved_location" westus2

new_case explicit-location-unchanged
printf '1' > "$case_dir/live"
TEST_GATEWAY_LOCATION=westus2 run_lifecycle prepare
[ ! -f "$case_dir/preserved_location" ] || fail "explicit gateway location was overwritten"

new_case preserve-location-failure
printf '1' > "$case_dir/live"
if TEST_GATEWAY_LOCATION= STUB_CONFIGURED_LOCATION= STUB_ENV_SET_FAILURE=1 run_lifecycle prepare; then
  fail "azd location persistence failure was ignored"
fi
assert_error_contains "$error_file" "could not preserve the existing AI Gateway location"
[ ! -f "$case_dir/delete_count" ] || fail "gateway was deleted after persistence failed"

new_case regional-capacity
if TEST_GATEWAY_LOCATION= STUB_CONFIGURED_LOCATION= STUB_AZURE_LOCATION=northcentralus STUB_REGIONAL_COUNT=5 STUB_CAPACITY_LOCATION=westcentralus run_lifecycle_without_gateway_values prepare; then
  fail "regional gateway limit was ignored"
fi
assert_error_contains "$error_file" "region westcentralus already has 5 AI Gateways"
assert_error_contains "$error_file" "azd env set AI_GATEWAY_LOCATION"

new_case regional-capacity-read-failure
if STUB_RESOURCE_LIST_FAILURE=1 run_lifecycle prepare; then
  fail "regional capacity read failure was ignored"
fi
assert_error_contains "$error_file" "could not check AI Gateway regional capacity"

new_case failed-owned-discovered
printf '1' > "$case_dir/live"
printf 'Failed' > "$case_dir/provisioning_state"
STUB_DISCOVERY_ENABLED=1
export STUB_DISCOVERY_ENABLED
run_lifecycle_without_gateway_values prepare
unset STUB_DISCOVERY_ENABLED
assert_file_value "$case_dir/live" 0
assert_file_value "$case_dir/delete_count" 1
assert_contains "$output_file" "Recovering terminal-Failed"

new_case failed-owned
printf '1' > "$case_dir/live"
printf 'Failed' > "$case_dir/provisioning_state"
run_lifecycle prepare
assert_file_value "$case_dir/live" 0
assert_file_value "$case_dir/delete_count" 1
assert_contains "$marker_file" "state=settled"
assert_contains "$output_file" "Recovering terminal-Failed"

new_case failed-owned-deleting-transition
printf '1' > "$case_dir/live"
printf 'Failed' > "$case_dir/provisioning_state"
STUB_TRANSIENT_DELETE=1
export STUB_TRANSIENT_DELETE
run_lifecycle prepare
unset STUB_TRANSIENT_DELETE
assert_file_value "$case_dir/live" 0
assert_file_value "$case_dir/delete_count" 1
assert_contains "$output_file" "Waiting for AI Gateway aigw-abc12345 to finish deleting"
assert_contains "$marker_file" "state=settled"

new_case already-deleting
printf '1' > "$case_dir/live"
printf 'Succeeded' > "$case_dir/provisioning_state"
printf 'Deleting' > "$case_dir/target_state"
STUB_TRANSIENT_DELETE=1
export STUB_TRANSIENT_DELETE
run_lifecycle prepare
unset STUB_TRANSIENT_DELETE
[ ! -f "$case_dir/delete_count" ] || fail "already-deleting gateway received another DELETE"
assert_file_value "$case_dir/live" 0
assert_contains "$output_file" "Waiting for environment-owned AI Gateway"
assert_contains "$marker_file" "state=settled"

new_case postdown-already-deleting
printf '1' > "$case_dir/live"
printf 'Succeeded' > "$case_dir/provisioning_state"
printf 'Deleting' > "$case_dir/target_state"
STUB_TRANSIENT_DELETE=1
export STUB_TRANSIENT_DELETE
run_lifecycle cleanup
unset STUB_TRANSIENT_DELETE
[ ! -f "$case_dir/delete_count" ] || fail "postdown sent another DELETE to an already-deleting gateway"
assert_file_value "$case_dir/live" 0
assert_contains "$output_file" "Waiting for environment-owned AI Gateway"
assert_contains "$marker_file" "state=settled"

new_case mismatched-ownership
printf '1' > "$case_dir/live"
printf 'Failed' > "$case_dir/provisioning_state"
printf 'another-environment' > "$case_dir/owner"
if run_lifecycle prepare; then
  fail "mismatched ownership was accepted"
fi
[ ! -f "$case_dir/delete_count" ] || fail "mismatched gateway was deleted"
assert_error_contains "$error_file" "expected azd-env-name=tues"

new_case postdown-delete
printf '1' > "$case_dir/live"
run_lifecycle cleanup
assert_file_value "$case_dir/live" 0
assert_file_value "$case_dir/delete_count" 1
assert_contains "$marker_file" "state=settled"

new_case recent-identity-failure
STUB_FAILED_DEPLOYMENT=tues-failed-deployment
export STUB_FAILED_DEPLOYMENT
run_lifecycle_without_gateway_values prepare
unset STUB_FAILED_DEPLOYMENT
assert_contains "$marker_file" "failure_id=tues-failed-deployment:"
assert_contains "$marker_file" "state=settled"

new_case unowned-recent-failure
STUB_FAILED_DEPLOYMENT=tues-unowned-failed-deployment
STUB_GROUP_OWNER=another-environment
export STUB_FAILED_DEPLOYMENT STUB_GROUP_OWNER
if run_lifecycle_without_gateway_values prepare; then
  fail "mismatched failed-deployment ownership was accepted"
fi
unset STUB_FAILED_DEPLOYMENT STUB_GROUP_OWNER
[ ! -f "$marker_file" ] || fail "unowned failure created a lifecycle marker"
assert_error_contains "$error_file" "resource group is tagged for azd environment another-environment"

new_case nested-recent-identity-failure
STUB_FAILED_DEPLOYMENT=tues-nested-failed-deployment
STUB_NESTED_FAILURE=1
export STUB_FAILED_DEPLOYMENT STUB_NESTED_FAILURE
run_lifecycle_without_gateway_values prepare
unset STUB_FAILED_DEPLOYMENT STUB_NESTED_FAILURE
assert_contains "$marker_file" "failure_id=tues-nested-failed-deployment:"
assert_contains "$marker_file" "Microsoft.Resources/deployments/ai-gateway-test"
assert_contains "$marker_file" "state=settled"

if [ "$test_shell" = "powershell" ]; then
  new_case failed-operation-inspection
  STUB_FAILED_DEPLOYMENT=tues-failed-deployment STUB_OPERATION_FAILURE=1
  export STUB_FAILED_DEPLOYMENT STUB_OPERATION_FAILURE
  if run_lifecycle_without_gateway_values prepare; then
    fail "operation inspection failure was accepted"
  fi
  unset STUB_FAILED_DEPLOYMENT STUB_OPERATION_FAILURE
  [ ! -f "$marker_file" ] || fail "failed operation inspection created a lifecycle marker"
  assert_error_contains "$error_file" "could not inspect operations"
fi

new_case empty-postdown
run_lifecycle_without_gateway_values cleanup
[ ! -f "$marker_file" ] || fail "empty postdown created a lifecycle marker"
assert_contains "$output_file" "no lifecycle cleanup is needed"

new_case settle-exhausted
cat > "$marker_file" <<'MARKER'
version=1
environment_name=tues
subscription_id=00000000-0000-0000-0000-000000000001
resource_group=rg-tues-abc12345-gateway
gateway_name=aigw-abc12345
location=eastus2
state=ready
action_epoch=0
failure_id=
MARKER
TEST_SETTLE_SECONDS=30 TEST_TIMEOUT_SECONDS=0
export TEST_SETTLE_SECONDS TEST_TIMEOUT_SECONDS
if run_lifecycle prepare; then
  fail "identity settle exhaustion reported success"
fi
unset TEST_SETTLE_SECONDS TEST_TIMEOUT_SECONDS
assert_error_contains "$error_file" "cleanup did not remain quiet"
assert_error_contains "$error_file" "rerun 'azd provision'"
assert_error_contains "$error_file" "run 'azd down'"
assert_contains "$marker_file" "state=pending"

if [ "$require_az_cmd" = "1" ]; then
  [ -s "$case_dir/az-cmd-calls" ] || fail "PowerShell lifecycle did not execute az.cmd"
fi
echo "$test_shell lifecycle matrix passed."
done

if grep -n -- '--query' "$repo_root"/infra/scripts/*.ps1 "$repo_root"/scripts/*.ps1; then
  fail "PowerShell scripts must parse Azure CLI JSON without JMESPath arguments"
fi
TEST_REPO_ROOT="$repo_root" pwsh -NoLogo -NoProfile -Command '
  $ErrorActionPreference = "Stop"
  $paths = @((Join-Path $env:TEST_REPO_ROOT "infra/scripts"), (Join-Path $env:TEST_REPO_ROOT "scripts"))
  foreach ($file in (Get-ChildItem $paths -Filter *.ps1 -Recurse)) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw ($errors | Out-String) }
  }
'

for token in \
  "2026-11-01" \
  "Microsoft.ApiManagement/aigateways" \
  "Standard" \
  "azd-env-name" \
  "FailedIdentityOperation" \
  "ActivationFailed" \
  "If-Match=*" \
  "APIM_LIFECYCLE_IDENTITY_SETTLE_SECONDS" \
  "APIM_LIFECYCLE_OPERATION_TIMEOUT_SECONDS"; do
  assert_contains "$lifecycle_script" "$token"
  assert_contains "$powershell_script" "$token"
done
for legacy_contract in \
  "Microsoft.ApiManagement/service" \
  "deletedservices" \
  "AIGateway"; do
  assert_not_contains "$lifecycle_script" "$legacy_contract"
  assert_not_contains "$powershell_script" "$legacy_contract"
done

assert_contains "$repo_root/azure.yaml" "postdown:"
assert_contains "$repo_root/azure.yaml" "manage-ai-gateway-lifecycle.sh cleanup"
assert_contains "$repo_root/azure.yaml" "manage-ai-gateway-lifecycle.ps1 cleanup"
assert_contains "$repo_root/infra/scripts/configure-ai-gateway.sh" "manage-ai-gateway-lifecycle.sh\" prepare"
assert_contains "$repo_root/infra/scripts/configure-ai-gateway.ps1" "manage-ai-gateway-lifecycle.ps1\") prepare"
for postprovision_script in \
  "$repo_root/infra/scripts/configure-ai-gateway.sh" \
  "$repo_root/infra/scripts/configure-ai-gateway.ps1"; do
  assert_contains "$postprovision_script" "Microsoft.ApiManagement/aigateways"
  assert_contains "$postprovision_script" "Microsoft.ApiManagement/service"
  assert_contains "$postprovision_script" "frontend.defaultHostname"
  assert_contains "$postprovision_script" "/default/models/openai/v1/chat/completions"
  assert_contains "$postprovision_script" "contentSafety"
  assert_contains "$postprovision_script" "hateSeverity"
  assert_contains "$postprovision_script" "selfHarmSeverity"
  assert_contains "$postprovision_script" "sexualSeverity"
  assert_contains "$postprovision_script" "violenceSeverity"
  assert_contains "$postprovision_script" "Medium"
done

assert_contains "$repo_root/infra/scripts/configure-ai-gateway.sh" '"policies": [{'
assert_contains "$repo_root/infra/scripts/configure-ai-gateway.ps1" 'policies = @('
assert_not_contains "$repo_root/infra/scripts/configure-ai-gateway.sh" "jq "
assert_not_contains "$repo_root/infra/scripts/manage-ai-gateway-lifecycle.sh" "jq "

echo "APIM lifecycle tests passed."
