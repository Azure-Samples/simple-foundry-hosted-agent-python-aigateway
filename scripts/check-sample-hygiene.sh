#!/usr/bin/env bash
set -euo pipefail

audit=0
case "${1:-}" in
  "") ;;
  --audit) audit=1 ;;
  *) echo "Usage: $0 [--audit]" >&2; exit 2 ;;
esac
[ "$#" -le 1 ] || { echo "Usage: $0 [--audit]" >&2; exit 2; }

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
for command in git uv azd pwsh; do
  command -v "$command" >/dev/null || { echo "$command is required." >&2; exit 1; }
done
temporary="$(mktemp -d /tmp/sample-hygiene.XXXXXX)"
trap 'rm -rf "$temporary"' EXIT

if git grep -Fn -e 'packagefeed''proxy' -e 'pkgs.visual''studio.com' -e 'pkgs.dev.''azure.com'; then
  echo "Private package feed references must not be committed." >&2
  exit 1
else
  test "$?" -eq 1
fi

env -u UV_INDEX -u UV_INDEX_URL -u UV_DEFAULT_INDEX -u PIP_INDEX_URL \
  UV_FROZEN=0 UV_LOCKED=0 UV_NO_CONFIG=1 uv lock --check --offline

uv run --frozen --no-sync python - "$repo_root" "$temporary" <<'PY'
import copy
import pathlib
import shutil
import sys
import tomllib
import urllib.parse

import yaml

root, temporary = map(pathlib.Path, sys.argv[1:])
lock = tomllib.loads((root / "uv.lock").read_text())

def check_urls(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"url", "registry", "git"}:
                url = urllib.parse.urlsplit(item)
                if url.scheme != "https" or url.hostname not in {"pypi.org", "files.pythonhosted.org"}:
                    raise SystemExit("The lockfile contains a non-public package source.")
            else:
                check_urls(item)
    elif isinstance(value, list):
        for item in value:
            check_urls(item)
check_urls(lock)
agent = temporary / "agent"
agent.mkdir()
for filename in ("azure.yaml", "Dockerfile", "pyproject.toml", "main.py"):
    shutil.copyfile(root / filename, agent / filename)
routine_directory = temporary / "routine"
routine_directory.mkdir()
(routine_directory / "azure.yaml").write_text("name: routine-validation\n")
project = yaml.safe_load((root / "azure.yaml").read_text())
routine = copy.deepcopy(project["services"]["daily-repo-digest"])
for key in ("host", "uses"):
    routine.pop(key, None)
(routine_directory / "routine.yaml").write_text(yaml.safe_dump(routine))
PY

azd env new hygiene -C "$temporary/agent" --no-prompt
status=0
azd ai agent doctor --local-only -C "$temporary/agent" --no-prompt > "$temporary/doctor.log" 2>&1 || status=$?
cat "$temporary/doctor.log"
# Provisioned endpoint checks fail before deployment; the definition must pass.
[ "$status" -le 1 ] || exit "$status"
grep -F '(✓) agent definition valid (per service)' "$temporary/doctor.log"
azd ai routine add check-routine --file "$temporary/routine/routine.yaml" \
  -C "$temporary/routine" --no-prompt

if grep -n -- '--query' infra/scripts/*.ps1 scripts/*.ps1; then
  echo "PowerShell hooks must parse Azure CLI JSON instead of passing queries through az.cmd." >&2
  exit 1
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

if [ "$audit" -eq 1 ]; then
  uv export --frozen --format requirements-txt --no-emit-project \
    --output-file "$temporary/requirements.txt" > /dev/null
  uvx --from pip-audit==2.10.1 pip-audit --disable-pip --require-hashes \
    --requirement "$temporary/requirements.txt" --vulnerability-service osv
fi
echo "Sample hygiene checks passed."
