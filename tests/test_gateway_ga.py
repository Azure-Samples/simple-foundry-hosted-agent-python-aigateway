import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class GatewayGaPayloadTests(unittest.TestCase):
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
