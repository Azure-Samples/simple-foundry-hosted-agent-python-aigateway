import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class GatewayGaPayloadTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell 7 is required")
    def test_powershell_probes_handle_nonzero_native_exits(self) -> None:
        root = Path(__file__).resolve().parents[1]
        source = (root / "infra/scripts/configure-ai-gateway.ps1").read_text()
        github_probe = '$githubToken = ""' + source.split('$githubToken = ""', 1)[1].split(
            "\nif ([string]::IsNullOrWhiteSpace($githubToken))", 1
        )[0]
        toolbox_probe = source.split(
            'Write-Host "Connecting Foundry Toolbox using the Bicep-provisioned aigw-github connection."\n', 1
        )[1].split("\n$toolboxEndpoint =", 1)[0]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name in ("az", "azd", "gh"):
                stub = directory / name
                stub.write_text(
                    "#!/usr/bin/env bash\nset -eu\n"
                    'printf "%s\\n" "$*" >> "$TEST_NATIVE_CALLS"\n'
                    'if [ "$1 $2" = "account show" ]; then\n'
                    '  printf \'{"id":"fallback-subscription"}\\n\'\n'
                    "  exit 0\nfi\n"
                    'if [ "$1 $2 $3" = "ai toolbox create" ]; then\n'
                    '  printf \'{"endpoint":"https://toolbox.invalid/created"}\\n\'\n'
                    "  exit 0\nfi\n"
                    "exit 7\n"
                )
                stub.chmod(0o755)
            script = directory / "probes.ps1"
            script.write_text(
                "$ErrorActionPreference = 'Stop'\n"
                "$tokens = $null; $errors = $null\n"
                "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
                "$env:TEST_CONFIGURE_SCRIPT, [ref]$tokens, [ref]$errors)\n"
                "$functions = $ast.FindAll({ param($node) "
                "$node -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)\n"
                "foreach ($function in $functions) { Invoke-Expression $function.Extent.Text }\n"
                "foreach ($preference in @($false, $true)) {\n"
                "  $PSNativeCommandUseErrorActionPreference = $preference\n"
                "  if ((Get-AzdValue 'MISSING') -ne '') { throw 'Missing azd value accepted' }\n"
                "  if (Test-AzRestResource 'https://resource.invalid/') { throw 'Failed GET accepted' }\n"
                "  if ($null -ne (Get-OptionalAzRestJson 'https://resource.invalid/')) { throw 'Failed JSON GET accepted' }\n"
                "  $env:AZURE_SUBSCRIPTION_ID = 'configured-subscription'\n"
                "  if ((Get-SubscriptionId) -ne 'configured-subscription') { throw 'Configured subscription ignored' }\n"
                "  if ((Get-Content $env:TEST_NATIVE_CALLS) -match 'account show') { throw 'Eager account probe' }\n"
                "  Remove-Item Env:AZURE_SUBSCRIPTION_ID\n"
                "  if ((Get-SubscriptionId) -ne 'fallback-subscription') { throw 'JSON account fallback failed' }\n"
                "  $env:GITHUB_TOKEN = 'restore-test-only'\n"
                f"  {github_probe}\n"
                "  if ($githubToken -ne '') { throw 'Failed GitHub probe accepted' }\n"
                "  if ($env:GITHUB_TOKEN -ne 'restore-test-only') { throw 'GitHub environment not restored' }\n"
                "  $toolboxName = 'test-tools'; $projectEndpoint = 'https://project.invalid/'\n"
                "  $repoRoot = $env:TEST_REPO_ROOT\n"
                f"  {toolbox_probe}\n"
                "  if (($toolboxJson | ConvertFrom-Json).endpoint -ne 'https://toolbox.invalid/created') { throw 'Toolbox fallback failed' }\n"
                "  if ($PSNativeCommandUseErrorActionPreference -ne $preference) { throw 'Native preference leaked' }\n"
                "  Remove-Item $env:TEST_NATIVE_CALLS\n"
                "}\n"
            )
            result = subprocess.run(
                ["pwsh", "-NoLogo", "-NoProfile", "-File", str(script)],
                env={
                    **os.environ,
                    "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                    "TEST_NATIVE_CALLS": str(directory / "native-calls"),
                    "TEST_CONFIGURE_SCRIPT": str(root / "infra/scripts/configure-ai-gateway.ps1"),
                    "TEST_REPO_ROOT": str(root),
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_postprovision_shells_emit_matching_ga_wire_contracts(self) -> None:
        root = Path(__file__).resolve().parents[1] / "infra/scripts"
        payloads = {}
        for shell, suffix in (("bash", "sh"), ("pwsh", "ps1")):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as temporary:
                source = (root / f"configure-ai-gateway.{suffix}").read_text()
                if shell == "bash":
                    escape = source.split("json_escape() {", 1)[1].split("\n}", 1)[0]
                    tool = source.split('cat > "$tool_server_body" <<EOF\n', 1)[1].split("\nEOF", 1)[0]
                    exporter = next(line for line in source.splitlines() if 'exporter_body="' in line)
                    script = (
                        f"set -eu\njson_escape() {{{escape}\n}}\n"
                        "GITHUB_MCP_SERVER=https://github.invalid/mcp/\n"
                        "GITHUB_MCP_TOOLS=list_pull_requests,list_issues,actions_list\n"
                        "github_authorization='Bearer test-only'\n"
                        "gateway_app_insights_id=/insights\n"
                        "metrics_endpoint=https://monitor.invalid/metrics\n"
                        "logs_endpoint=https://monitor.invalid/logs\n"
                        "traces_endpoint=https://monitor.invalid/traces\n"
                        f"cat <<EOF\n{tool}\nEOF\n{exporter}\nprintf '%s\\n' \"$exporter_body\"\n"
                    )
                else:
                    tool = source.split("$toolServerBody = @{", 1)[1].split(
                        '\nWrite-Host "Injecting', 1
                    )[0]
                    exporter = source.split("$exporterBody = @{", 1)[1].split(
                        '\n    Write-Host "Configuring', 1
                    )[0]
                    script = (
                        "$ErrorActionPreference='Stop'\n"
                        "$githubMcpServer='https://github.invalid/mcp/'\n"
                        "$githubMcpTools='list_pull_requests,list_issues,actions_list'\n"
                        "$githubAuthorization='Bearer test-only'\n"
                        "$gatewayAppInsightsId='/insights'\n"
                        "$metricsEndpoint='https://monitor.invalid/metrics'\n"
                        "$logsEndpoint='https://monitor.invalid/logs'\n"
                        "$tracesEndpoint='https://monitor.invalid/traces'\n"
                        f"$toolServerBody = @{{{tool}\n"
                        f"$exporterBody = @{{{exporter}\n"
                        "$toolServerBody | ConvertTo-Json -Depth 20 -Compress\n"
                        "$exporterBody | ConvertTo-Json -Depth 20 -Compress\n"
                    )
                path = Path(temporary) / f"payloads.{suffix}"
                path.write_text(script)
                result = subprocess.run(
                    [shell, str(path)], capture_output=True, text=True, timeout=30
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                decoder = json.JSONDecoder()
                tool_body, end = decoder.raw_decode(result.stdout.strip())
                exporter_body = json.loads(result.stdout.strip()[end:])
                payloads[shell] = (tool_body, exporter_body)
                properties = tool_body["properties"]
                self.assertEqual(properties["toolServerType"], "mcp")
                self.assertNotIn("failureMode", properties)
                endpoint = properties["endpoints"][0]
                self.assertEqual(endpoint["mode"], "failClosed")
                self.assertEqual(endpoint["mcp"]["endpoint"]["url"], "https://github.invalid/mcp/")
                self.assertNotIn("credentials", endpoint)
                headers = endpoint["authentication"]["headers"]
                self.assertEqual(
                    {header["name"]: header["value"] for header in headers},
                    {
                        "Authorization": "Bearer test-only",
                        "X-MCP-Readonly": "true",
                        "X-MCP-Tools": "list_pull_requests,list_issues,actions_list",
                    },
                )
                properties = exporter_body["properties"]
                self.assertEqual(properties["telemetryExporterType"], "OpenTelemetry")
                self.assertIs(properties["payloadCapture"], False)
                self.assertNotIn("applicationInsights", properties)
                self.assertEqual(
                    properties["authentication"]["managedIdentity"]["resource"],
                    "https://monitor.azure.com",
                )
                for signal in ("metrics", "logs", "traces"):
                    self.assertEqual(
                        properties["openTelemetry"][f"{signal}Endpoint"],
                        {"url": f"https://monitor.invalid/{signal}"},
                    )
                self.assertNotIn("credentials", properties["openTelemetry"])
        if len(payloads) == 2:
            self.assertEqual(payloads["bash"], payloads["pwsh"])
