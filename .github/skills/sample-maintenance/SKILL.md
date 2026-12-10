---
name: sample-maintenance
description: Check this sample before a PR and refresh compatible dependencies without changing active developer environments.
---

# Sample maintenance

Use this skill before opening or updating a PR, or when asked to refresh
dependencies. Read `AGENTS.md` first. Do not change `.azure/` or `.env`.

## Check

With Python 3.13+, uv, PowerShell 7, azd, and its Foundry/routines extensions
installed, run:

```bash
bash scripts/check-sample-hygiene.sh --audit
bash tests/test-apim-lifecycle.sh
bash tests/test-ai-gateway-model-registration.sh
uv run --frozen python -m unittest discover -s tests -v
```

The hygiene script checks public package sources, offline lock consistency,
agent and routine definitions in temporary projects, PowerShell syntax, and
native-command query safety. Audit mode checks the exact locked requirements
using pinned pip-audit and OSV, without re-resolving dependencies.
Failures block the PR checks; do not suppress findings or skip checks.

Run the container smoke command from `AGENTS.md` in both local and hosted modes
(the script runs both by default). Hosted startup sets
`FOUNDRY_HOSTING_ENVIRONMENT=hosted` and
`FOUNDRY_PROJECT_ENDPOINT=https://example.services.ai.azure.com/api/projects/test`.
Require readiness and successful Responses requests in each mode, not just
local startup, to catch hosted-only AgentServer requirements.

## Refresh dependencies

1. Make a scratch copy of source files under `/tmp`. Exclude `.azure/`, `.env`,
   and virtual environments. Keep the developer's deployed environment intact.
2. On corporate machines, configure the Microsoft mirror in the scratch shell:

   ```bash
   mirror="https://packagefeed""proxy.microsoft.io/pypi/simple/"
   export UV_INDEX_URL="$mirror" UV_DEFAULT_INDEX="$mirror" PIP_INDEX_URL="$mirror"
   export UV_INDEX="$mirror"
   ```

3. Check current package releases through that mirror. Update direct minimum
   versions and relevant transitive constraints in `pyproject.toml`.
   Run `UV_FROZEN=0 UV_LOCKED=0 uv lock --upgrade`, then `uv sync --frozen`
   and the tests in the scratch copy. Choose the latest compatible versions;
   never override upstream dependency bounds just to select a newer release.
   Record any compatibility limit in the maintenance handoff.
4. Run `python scripts/normalize-public-lock.py` in the scratch copy. It
   downloads mirror artifacts with TLS verification, verifies their SHA-256
   and sizes, computes BLAKE2b-256, and writes canonical
   `https://files.pythonhosted.org/packages/<2>/<2>/<remaining>/<filename>`
   URLs. Registry sources become `https://pypi.org/simple`. Never put private
   proxy or Azure Artifacts hostnames in tracked files.
5. Copy only the intended manifest, lockfile, code, tests, and documentation
   changes back. Run the hygiene audit and remaining validation commands from
   `AGENTS.md`. Do not contact public package indexes locally when corporate
   policy requires the mirror; an offline public-lock check is safe.
6. Use a neutral maintenance commit title, sign the commit, verify its
   signature locally and on GitHub, and require the exact-head CI checks to
   pass. Do not put sensitive audit details in public commit messages.

## Ongoing maintenance

CI runs the same checks on PRs, pushes to `main`, every Monday, and manual
dispatch. Dependabot opens grouped weekly updates for uv, container images,
and GitHub Actions. Its PRs must pass the same checks. Scheduled checks detect
new audit findings and extension schema changes even when the lockfile has not
changed. A repository administrator must configure the CI checks as required
branch rules to prevent merges when they fail.
