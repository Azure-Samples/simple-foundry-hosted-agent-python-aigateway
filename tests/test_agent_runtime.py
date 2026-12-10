from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mcp
import yaml
from agent_framework import Agent, FunctionInvocationContext
from agent_framework._tools import _validate_arguments_against_schema
from agent_framework.openai import OpenAIChatClient
from agent_framework_foundry_hosting import FoundryToolbox, ResponsesHostServer
from azure.ai.agentserver.responses import InMemoryResponseProvider
from mcp import types
from mcp.client.subscriptions import ListenNotSupportedError
from openai import AsyncOpenAI

from github_mcp_middleware import compact_github_results
import main
import repo_digest_agent


class DeploymentConfigurationTests(unittest.TestCase):
    def test_routine_uses_ga_field_names(self) -> None:
        root = Path(__file__).resolve().parents[1]
        project = yaml.safe_load((root / "azure.yaml").read_text())
        routine = project["services"]["daily-repo-digest"]
        self.assertNotIn("agent_name", routine["action"])
        self.assertNotIn("cron_expression", routine["triggers"]["default"])
        self.assertNotIn("time_zone", routine["triggers"]["default"])
        self.assertEqual(
            routine["action"]["agentName"],
            "simple-foundry-hosted-agent-python-aigateway",
        )
        self.assertEqual(routine["triggers"]["default"]["cronExpression"], "0 9 * * *")
        self.assertEqual(routine["triggers"]["default"]["timeZone"], "America/Los_Angeles")

    def test_hosted_agent_uses_service_level_startup_command(self) -> None:
        root = Path(__file__).resolve().parents[1]
        project = yaml.safe_load((root / "azure.yaml").read_text())
        service = project["services"]["simple-foundry-hosted-agent-python-aigateway"]
        self.assertNotIn("config", service)
        self.assertEqual(service["startupCommand"], "uv run --frozen --no-dev python main.py")

    def test_postup_prints_the_readme_invoke_command_on_both_platforms(self) -> None:
        root = Path(__file__).resolve().parents[1]
        project = yaml.safe_load((root / "azure.yaml").read_text())
        command = (
            'azd ai agent invoke '
            '"Create a concise daily repo digest for microsoft/agent-framework."'
        )
        self.assertIn(command, (root / "README.md").read_text())
        outputs = []
        for platform, shell, filename, run in (
            ("windows", "pwsh", "show-next-steps.ps1", "./infra/scripts/show-next-steps.ps1"),
            ("posix", "sh", "show-next-steps.sh", "bash ./infra/scripts/show-next-steps.sh"),
        ):
            with self.subTest(platform=platform):
                hook = project["hooks"]["postup"][platform]
                self.assertEqual(hook, {"shell": shell, "run": run, "interactive": True})
                path = root / "infra/scripts" / filename
                arguments = (
                    ["pwsh", "-NoLogo", "-NoProfile", "-File", str(path)]
                    if platform == "windows"
                    else ["bash", str(path)]
                )
                result = subprocess.run(
                    arguments, cwd=root, capture_output=True, text=True, timeout=30
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(command, result.stdout.splitlines())
                outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])


class AgentConstructionTests(unittest.TestCase):
    def test_build_agent_uses_configured_client_and_toolbox(self) -> None:
        client = OpenAIChatClient(model="gpt-latest", api_key="test-key")
        toolbox = FoundryToolbox(
            object(),
            url="http://localhost/toolbox",
            name="repo-digest-tools",
        )
        try:
            with (
                patch.object(repo_digest_agent, "_gateway_client", return_value=client),
                patch.object(repo_digest_agent, "_github_toolbox", return_value=toolbox),
            ):
                agent = repo_digest_agent.build_agent()

            self.assertIsInstance(agent, Agent)
            self.assertIs(agent.client, client)
            self.assertEqual(agent.default_options["store"], False)
            self.assertEqual(agent.default_options["max_tokens"], 2_048)
            self.assertNotIn("extra_headers", agent.default_options)
            self.assertIn(toolbox, agent.mcp_tools)
        finally:
            asyncio.run(toolbox.close())

    def test_host_server_receives_agent_factory_and_history_source(self) -> None:
        server = Mock()
        with patch.object(main, "ResponsesHostServer", return_value=server) as host_server:
            main.main()

        host_server.assert_called_once_with(agent=main.build_runtime_agent, history_source="agent_server")
        server.run.assert_called_once_with()

    def test_build_runtime_agent_reloads_dotenv_locally(self) -> None:
        sentinel = object()
        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(main, "load_dotenv") as reload_dotenv,
            patch.object(main, "build_agent", return_value=sentinel) as build_agent,
        ):
            os.environ.pop("FOUNDRY_HOSTING_ENVIRONMENT", None)
            result = main.build_runtime_agent()

        self.assertIs(result, sentinel)
        reload_dotenv.assert_called_once_with(override=True)
        build_agent.assert_called_once_with()


class _UnsupportedListen:
    async def __aenter__(self) -> None:
        raise ListenNotSupportedError(None)

    async def __aexit__(self, *args: object) -> None:
        return None


class _FakeMCPClient:
    protocol_version = "2025-03-26"
    server_capabilities = types.ServerCapabilities(tools=types.ToolsCapability(listChanged=True))
    session = SimpleNamespace(initialize_result=None)

    def __init__(self) -> None:
        self.listen_calls = 0

    async def __aenter__(self) -> _FakeMCPClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def listen(self, **kwargs: object) -> _UnsupportedListen:
        self.listen_calls += 1
        return _UnsupportedListen()

    async def list_tools(self, *, cursor: str | None = None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[])


class FoundryToolboxConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_loads_subscription_recovery_dependency(self) -> None:
        mcp_client = _FakeMCPClient()
        toolbox = FoundryToolbox(
            object(),
            url="http://localhost/toolbox",
            name="repo-digest-tools",
        )
        try:
            with patch.object(mcp, "Client", return_value=mcp_client):
                await toolbox.connect()

            self.assertTrue(toolbox.is_connected)
            self.assertEqual(mcp_client.listen_calls, 1)
        finally:
            await toolbox.close()


class GitHubActionsSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def test_workflow_arguments_match_the_mcp_per_page_schema(self) -> None:
        mcp_tool = types.Tool(
            name="github_actions_list",
            inputSchema={
                "type": "object",
                "properties": {
                    "method": {"type": "string"},
                    "workflow_runs_filter": {"type": "object"},
                    "perPage": {"type": "integer"},
                    "page": {"type": "integer"},
                },
                "required": ["method"],
                "additionalProperties": False,
            },
        )
        context = FunctionInvocationContext(
            function=SimpleNamespace(name="aigw-github___github_actions_list"),
            arguments={
                "method": "get_workflow_run",
                "workflow_runs_filter": {"branch": "main"},
                "per_page": 25,
            },
        )

        async def validate_with_mcp_schema() -> None:
            context.arguments = _validate_arguments_against_schema(
                arguments=context.arguments,
                schema=mcp_tool.input_schema,
                tool_name=mcp_tool.name,
            )
            context.result = json.dumps({"workflow_runs": []})

        await compact_github_results(context, validate_with_mcp_schema)

        self.assertEqual(context.arguments["perPage"], 100)
        self.assertNotIn("per_page", context.arguments)
        self.assertEqual(context.arguments["method"], "list_workflow_runs")


class ResponsesHostingTests(unittest.IsolatedAsyncioTestCase):
    async def test_stored_streaming_and_unstored_non_streaming_requests(self) -> None:
        model_requests: list[tuple[dict[str, object], httpx.Headers]] = []
        message = {
            "id": "msg_1",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Hello", "annotations": []}],
        }
        completed_response = {
            "id": "resp_1",
            "object": "response",
            "created_at": 0,
            "model": "gpt-latest",
            "status": "completed",
            "output": [message],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        }
        events = [
            {
                "type": "response.created",
                "response": {**completed_response, "status": "in_progress", "output": []},
            },
            {
                "type": "response.in_progress",
                "response": {**completed_response, "status": "in_progress", "output": []},
            },
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {**message, "status": "in_progress"},
            },
            {
                "type": "response.content_part.added",
                "output_index": 0,
                "item_id": "msg_1",
                "content_index": 0,
                "part": {"type": "output_text", "text": "", "annotations": []},
            },
            {
                "type": "response.output_text.delta",
                "output_index": 0,
                "item_id": "msg_1",
                "content_index": 0,
                "delta": "Hello",
            },
            {
                "type": "response.output_text.done",
                "output_index": 0,
                "item_id": "msg_1",
                "content_index": 0,
                "text": "Hello",
            },
            {
                "type": "response.content_part.done",
                "output_index": 0,
                "item_id": "msg_1",
                "content_index": 0,
                "part": {
                    "type": "output_text",
                    "text": "Hello",
                    "annotations": [],
                },
            },
            {"type": "response.output_item.done", "output_index": 0, "item": message},
            {"type": "response.completed", "response": completed_response},
        ]
        for sequence_number, event in enumerate(events):
            event["sequence_number"] = sequence_number
        stream_body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

        async def model_handler(request: httpx.Request) -> httpx.Response:
            model_requests.append((json.loads(request.content), request.headers))
            return httpx.Response(
                200,
                text=stream_body,
                headers={"content-type": "text/event-stream"},
            )

        model_http_client = httpx.AsyncClient(transport=httpx.MockTransport(model_handler))
        agent_factory_calls = 0

        def create_test_chat_client(**kwargs: object) -> OpenAIChatClient:
            openai_client = AsyncOpenAI(
                api_key=kwargs["api_key"],
                base_url=kwargs["base_url"],
                default_headers=kwargs.get("default_headers"),
                http_client=model_http_client,
                max_retries=0,
            )
            return OpenAIChatClient(
                model=kwargs["model"],
                async_client=openai_client,
            )

        def build_test_agent() -> Agent:
            nonlocal agent_factory_calls
            agent_factory_calls += 1
            return repo_digest_agent.build_agent()

        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "AZURE_AI_GATEWAY_ENDPOINT": "https://mock.invalid/",
                        "AZURE_AI_GATEWAY_MODEL": "gpt-latest",
                    },
                ),
                patch.object(
                    repo_digest_agent, "_gateway_bearer_token_provider",
                    return_value=AsyncMock(return_value="entra-local-token"),
                ),
                patch.object(repo_digest_agent, "OpenAIChatClient", side_effect=create_test_chat_client),
                patch.object(repo_digest_agent, "_github_toolbox", return_value=None),
            ):
                server = ResponsesHostServer(
                    agent=build_test_agent,
                    history_source="agent_server",
                    response_store=InMemoryResponseProvider(),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server),
                    base_url="http://test",
                ) as app:
                    stored = await app.post(
                        "/responses",
                        json={"input": "Say hello.", "store": True, "stream": True},
                    )
                    unstored = await app.post(
                        "/responses",
                        json={"input": "Say hello.", "store": False, "stream": False},
                    )

            self.assertEqual(stored.status_code, 200, stored.text)
            self.assertIn("event: response.completed", stored.text)
            self.assertEqual(unstored.status_code, 200, unstored.text)
            self.assertEqual(unstored.json()["status"], "completed")
            output_text = unstored.json()["output"][0]["content"][0]["text"]
            self.assertEqual(output_text, "Hello")
            self.assertEqual(agent_factory_calls, 2)
            self.assertEqual(len(model_requests), 2)
            for payload, headers in model_requests:
                self.assertIs(payload["store"], False)
                self.assertEqual(payload["model"], "gpt-latest")
                self.assertIsNone(headers.get("api-key"))
                self.assertEqual(headers.get("authorization"), "Bearer entra-local-token")
        finally:
            await model_http_client.aclose()

    async def test_managed_identity_bearer_auth(self) -> None:
        model_requests: list[tuple[dict[str, object], httpx.Headers]] = []
        message = {
            "id": "msg_mi_1",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "MI_OK", "annotations": []}],
        }
        completed_response = {
            "id": "resp_mi_1",
            "object": "response",
            "created_at": 0,
            "model": "gpt-latest",
            "status": "completed",
            "output": [message],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
        }
        events = [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": {**completed_response, "status": "in_progress", "output": []},
            },
            {
                "type": "response.completed",
                "sequence_number": 1,
                "response": completed_response,
            },
        ]
        stream_body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

        async def model_handler(request: httpx.Request) -> httpx.Response:
            model_requests.append((json.loads(request.content), request.headers))
            return httpx.Response(
                200,
                text=stream_body,
                headers={"content-type": "text/event-stream"},
            )

        model_http_client = httpx.AsyncClient(transport=httpx.MockTransport(model_handler))

        def managed_provider() -> object:
            with patch.dict(os.environ, {"FOUNDRY_HOSTING_ENVIRONMENT": "test"}):
                return token_provider_factory()

        token_provider_factory = repo_digest_agent._gateway_bearer_token_provider

        def create_test_chat_client(**kwargs: object) -> OpenAIChatClient:
            openai_client = AsyncOpenAI(
                api_key=kwargs["api_key"],
                base_url=kwargs["base_url"],
                default_headers=kwargs.get("default_headers"),
                http_client=model_http_client,
                max_retries=0,
            )
            return OpenAIChatClient(
                model=kwargs["model"],
                async_client=openai_client,
            )

        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "AZURE_AI_GATEWAY_ENDPOINT": "https://mock.invalid/",
                        "AZURE_AI_GATEWAY_MODEL": "gpt-latest",
                    },
                    clear=False,
                ),
                patch.object(
                    repo_digest_agent,
                    "get_bearer_token_provider",
                    return_value=lambda: "entra-mi-token",
                ) as token_provider_mock,
                patch.object(repo_digest_agent, "_gateway_bearer_token_provider",
                             side_effect=managed_provider),
                patch.object(repo_digest_agent, "OpenAIChatClient", side_effect=create_test_chat_client),
                patch.object(repo_digest_agent, "_github_toolbox", return_value=None),
            ):
                server = ResponsesHostServer(
                    agent=repo_digest_agent.build_agent,
                    history_source="agent_server",
                    response_store=InMemoryResponseProvider(),
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server),
                    base_url="http://test",
                ) as app:
                    resp = await app.post(
                        "/responses",
                        json={"input": "Verify MI auth.", "store": False, "stream": False},
                    )

            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["status"], "completed")
            token_provider_mock.assert_called_once()
            self.assertEqual(token_provider_mock.call_args.args[1], "https://ai.gateway.azure.com/.default")
            self.assertEqual(len(model_requests), 1)
            _, headers = model_requests[0]
            self.assertEqual(headers.get("authorization"), "Bearer entra-mi-token")
            self.assertIsNone(headers.get("api-key"))
        finally:
            await model_http_client.aclose()


class DelegatedTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_uses_scope_and_caches_until_refresh(self) -> None:
        result = SimpleNamespace(stdout=json.dumps({"accessToken": "local-token", "expires_on": 2000}))
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(repo_digest_agent.subprocess, "run", return_value=result) as run,
            patch.object(repo_digest_agent.time, "time", return_value=1000) as clock,
        ):
            provider = repo_digest_agent._gateway_bearer_token_provider()
            self.assertEqual(await provider(), "local-token")
            self.assertEqual(await provider(), "local-token")
            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0],
                ["az", "account", "get-access-token", "--scope",
                 "https://ai.gateway.azure.com/Data.All", "--output", "json"],
            )
            clock.return_value = 1750
            self.assertEqual(await provider(), "local-token")
            self.assertEqual(run.call_count, 2)

    async def test_cli_failure_is_redacted_and_does_not_fall_back(self) -> None:
        for failure in (
            subprocess.CalledProcessError(1, "az", stderr="sensitive"),
            subprocess.TimeoutExpired("az", 30),
            FileNotFoundError("az"),
        ):
            with (
                self.subTest(failure=type(failure).__name__),
                patch.dict(os.environ, {}, clear=True),
                patch.object(repo_digest_agent.subprocess, "run", side_effect=failure),
                patch.object(repo_digest_agent, "get_bearer_token_provider") as managed,
            ):
                with self.assertRaisesRegex(RuntimeError, "Run az login") as caught:
                    await repo_digest_agent._gateway_bearer_token_provider()()
                self.assertNotIn("sensitive", str(caught.exception))
                managed.assert_not_called()

    async def test_invalid_cli_token_response_fails(self) -> None:
        for response in ("not-json", "{}", '{"accessToken":"","expires_on":2000}',
                         '{"accessToken":"expired","expires_on":900}'):
            with (
                self.subTest(response=response),
                patch.dict(os.environ, {}, clear=True),
                patch.object(repo_digest_agent.time, "time", return_value=1000),
                patch.object(repo_digest_agent.subprocess, "run",
                             return_value=SimpleNamespace(stdout=response)),
            ):
                with self.assertRaisesRegex(RuntimeError, "delegated token"):
                    await repo_digest_agent._gateway_bearer_token_provider()()


class DeveloperEnvironmentTests(unittest.TestCase):
    def test_postdeploy_uses_agent_instance_identity_and_rejects_missing_identity(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for shell, suffix in (("bash", "sh"), ("pwsh", "ps1")):
            if not shutil.which(shell):
                continue
            for identity_present in (True, False):
                with (
                    self.subTest(shell=shell, identity_present=identity_present),
                    tempfile.TemporaryDirectory() as temporary,
                ):
                    work = Path(temporary)
                    azd = work / "azd"
                    azd.write_text(
                        f"#!{sys.executable}\n"
                        "import json, os, sys\n"
                        "if sys.argv[1:4] == ['ai', 'agent', 'show']:\n"
                        "    print(json.dumps({'instance_identity': {'principal_id': 'agent-instance'}}"
                        " if os.environ['HAS_IDENTITY'] == '1' else {'instance_identity': None}))\n"
                        "else:\n"
                        "    print({'AZURE_SUBSCRIPTION_ID': 'subscription',\n"
                        "        'AI_GATEWAY_RESOURCE_GROUP': 'gateway-group',\n"
                        "        'AI_GATEWAY_NAME': 'gateway',\n"
                        "        'AI_GATEWAY_DEFAULT_MODEL_ALIAS_RESOURCE_NAME': 'configured-alias'}"
                        "[sys.argv[-1]])\n",
                        encoding="utf-8",
                    )
                    az = work / "az"
                    az.write_text(
                        f"#!{sys.executable}\n"
                        "import json, pathlib, sys\n"
                        "pathlib.Path('az-call.json').write_text(json.dumps(sys.argv[1:]))\n",
                        encoding="utf-8",
                    )
                    azd.chmod(0o755)
                    az.chmod(0o755)
                    result = subprocess.run(
                        [shell, str(root / "infra/scripts" / f"configure-hosted-agent-rbac.{suffix}")],
                        cwd=work,
                        env={**os.environ, "PATH": f"{work}{os.pathsep}{os.environ['PATH']}",
                             "HAS_IDENTITY": "1" if identity_present else "0"},
                        capture_output=True, text=True, timeout=30,
                    )
                    call_file = work / "az-call.json"
                    if identity_present:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        args = json.loads(call_file.read_text())
                        self.assertIn("agentPrincipalId=agent-instance", args)
                        self.assertIn("aliasResourceName=configured-alias", args)
                        self.assertNotIn("projectPrincipalId", " ".join(args))
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("no instance identity", result.stderr)
                        self.assertFalse(call_file.exists())

    def test_helpers_create_environment_without_requesting_a_gateway_key(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for shell, script in (("bash", "create-dev-env.sh"), ("pwsh", "create-dev-env.ps1")):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as temporary:
                work = Path(temporary)
                cli = work / "azd"
                cli.write_text(
                    f"#!{sys.executable}\n"
                    "import sys\n"
                    "name = sys.argv[-1]\n"
                    "values = {'AZURE_AI_GATEWAY_ENDPOINT': 'https://gateway.invalid/',\n"
                    "'AZURE_AI_GATEWAY_MODEL': 'gpt-latest',\n"
                    "'AZURE_AI_GATEWAY_MINI_MODEL': 'gpt-mini-latest',\n"
                    "'TOOLBOX_ENDPOINT': 'https://toolbox.invalid/',\n"
                    "'TOOLBOX_NAME': 'repo-digest-tools',\n"
                    "'GITHUB_REPOSITORY': 'owner/repo'}\n"
                    "assert name in values, 'Unexpected credential lookup'\n"
                    "print(values[name])\n",
                    encoding="utf-8",
                )
                cli.chmod(0o755)
                result = subprocess.run(
                    [shell, str(root / "scripts" / script)],
                    cwd=work, env={**os.environ, "PATH": f"{work}{os.pathsep}{os.environ['PATH']}"},
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                content = (work / ".env").read_text(encoding="utf-8")
                self.assertIn('AZURE_AI_GATEWAY_MODEL="gpt-latest"', content)
                self.assertNotIn("KEY", content)
                self.assertNotIn("TOKEN", content)


if __name__ == "__main__":
    unittest.main()
