import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


class GatewayRegionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            ["az", "bicep", "build", "--file", str(root / "infra/main.bicep"), "--stdout"],
            capture_output=True, text=True, timeout=90, check=True,
        )
        cls.template = json.loads(result.stdout)
        cls.gateway_module = next(
            resource for resource in cls.template["resources"]
            if "ai-gateway-" in resource["name"]
        )["properties"]
        cls.agent_module = next(
            resource for resource in cls.template["resources"]
            if "foundry-agents-" in resource["name"]
        )["properties"]

    def evaluate(self, template, value, parameters):
        """Evaluate the ARM expression subset used by resource locations offline."""
        if not isinstance(value, str) or not value.startswith("["):
            return value
        tokens = iter(re.findall(r"'(?:[^']|'')*'|[A-Za-z_]\w*|\d+|[][(),]", value[1:-1]))
        token = next(tokens, None)

        def expression():
            nonlocal token
            name = token
            token = next(tokens, None)
            if name.startswith("'"):
                node = ("literal", name[1:-1].replace("''", "'"))
            elif name.isdigit():
                node = ("literal", int(name))
            else:
                self.assertEqual(token, "(")
                token = next(tokens, None)
                arguments = []
                while token != ")":
                    arguments.append(expression())
                    if token != ",":
                        break
                    token = next(tokens, None)
                self.assertEqual(token, ")")
                token = next(tokens, None)
                node = (name, arguments)
            while token == "[":
                token = next(tokens, None)
                index = expression()
                self.assertEqual(token, "]")
                token = next(tokens, None)
                node = ("index", [node, index])
            return node

        def run(node):
            name, args = node
            if name == "literal":
                return args
            if name == "if":
                return run(args[1] if run(args[0]) else args[2])
            values = [run(arg) for arg in args]
            if name == "parameters":
                key = values[0]
                result = parameters[key] if key in parameters else template["parameters"][key]["defaultValue"]
                return self.evaluate(template, result, parameters)
            if name == "variables":
                return self.evaluate(template, template["variables"][values[0]], parameters)
            functions = {
                "not": lambda item: not item,
                "empty": lambda item: not item,
                "contains": lambda items, item: item in items,
                "index": lambda items, item: items[item],
                "equals": lambda left, right: left == right,
                "format": lambda pattern, *items: pattern.format(*items),
                "length": len,
                "sub": lambda left, right: left - right,
                "take": lambda item, count: item[:count],
            }
            return functions[name](*values)

        result = run(expression())
        self.assertIsNone(token)
        return result

    def monitoring_locations(self, parameters):
        template = self.gateway_module["template"]
        return {
            resource["type"]: self.evaluate(template, resource["location"], parameters)
            for resource in template["resources"]
            if resource["type"] in ("Microsoft.Insights/components", "Microsoft.OperationalInsights/workspaces")
        }

    def test_selected_regions_and_explicit_gateway_override(self):
        for location, expected in {
            "eastus": "eastus", "eastus2": "eastus2", "westus": "westus2",
            "northcentralus": "westcentralus", "swedencentral": "swedencentral",
            "japaneast": "eastus2",
        }.items():
            for override in ("", "westus3"):
                with self.subTest(location=location, override=override):
                    parameters = {"location": location, "aiGatewayLocation": override}
                    gateway_location = self.evaluate(
                        self.template,
                        self.gateway_module["parameters"]["gatewayLocation"]["value"],
                        parameters,
                    )
                    self.assertEqual(gateway_location, override or expected)
                    self.assertEqual(self.evaluate(
                        self.template, self.template["outputs"]["AI_GATEWAY_LOCATION"]["value"],
                        parameters,
                    ), gateway_location)
                    monitoring = self.monitoring_locations({
                        "location": location, "gatewayLocation": gateway_location,
                    })
                    self.assertEqual(set(monitoring.values()), {
                        gateway_location if location == "northcentralus" else location,
                    })
                    agent_location = self.evaluate(
                        self.template, self.agent_module["parameters"]["location"]["value"], parameters,
                    )
                    for resource in self.agent_module["template"]["resources"]:
                        if resource["type"] == "Microsoft.Insights/components":
                            self.assertEqual(self.evaluate(
                                self.agent_module["template"], resource["location"],
                                {"location": agent_location},
                            ), location)
                            self.assertEqual(resource["properties"]["IngestionMode"], "LogAnalytics")

    def test_standalone_monitoring_fallbacks_and_override(self):
        for parameters, expected in (
            ({"location": "northcentralus"}, "centralus"),
            ({"location": "northcentralus", "gatewayLocation": "eastus2"}, "eastus2"),
            ({"location": "unsupported", "gatewayLocation": "unsupported"}, "centralus"),
            ({"location": "eastus", "monitoringLocation": "centralus"}, "centralus"),
        ):
            with self.subTest(parameters=parameters):
                self.assertEqual(set(self.monitoring_locations(parameters).values()), {expected})
        template = self.gateway_module["template"]
        self.assertEqual(
            set(template["parameters"]["monitoringLocation"]["allowedValues"]),
            {"", *template["variables"]["monitorAccountLocations"]},
        )
        self.assertNotIn("northcentralus", template["parameters"]["monitoringLocation"]["allowedValues"])

    def test_monitoring_names_preserve_supported_regions_and_allow_failed_deployment_retry(self):
        template = self.gateway_module["template"]
        for location, gateway_location in (("eastus2", "eastus2"), ("japaneast", "eastus2"), ("northcentralus", "westcentralus")):
            for resource in template["resources"]:
                if resource["type"] not in ("Microsoft.Insights/components", "Microsoft.OperationalInsights/workspaces"):
                    continue
                component = resource["type"] == "Microsoft.Insights/components"
                name_parameter = "appInsightsName" if component else "logAnalyticsWorkspaceName"
                base_name = "aigw-test-insights" if component else "aigw-test-logs"
                parameters = {"location": location, "gatewayLocation": gateway_location, "gatewayName": "aigw-test"}
                expected = base_name + ("-westcentralus" if location == "northcentralus" else "")
                self.assertEqual(self.evaluate(template, resource["name"], parameters), expected)
                self.assertEqual(self.evaluate(template, resource["name"], {
                    **parameters, name_parameter: "custom-monitoring-name",
                }), "custom-monitoring-name")

    def test_azd_binds_gateway_region_override(self):
        root = Path(__file__).resolve().parents[1]
        parameters = json.loads((root / "infra/main.parameters.json").read_text())
        self.assertEqual(parameters["parameters"]["aiGatewayLocation"]["value"], "${AI_GATEWAY_LOCATION}")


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
