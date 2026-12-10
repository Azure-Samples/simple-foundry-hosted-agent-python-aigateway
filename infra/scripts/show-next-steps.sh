#!/usr/bin/env bash
set -euo pipefail

printf '%s\n' \
  'Deployment completed. Try the hosted agent:' \
  '' \
  'azd ai agent invoke "Create a concise daily repo digest for microsoft/agent-framework."'
