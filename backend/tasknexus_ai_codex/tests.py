"""Codex CLI Provider 测试。

只导入 provider，可脱离宿主运行：在 backend 目录执行
    python -m unittest tasknexus_ai_codex.tests -v
fixtures/*_auth_error.jsonl 是 codex-cli 0.146.0 的真实 stdout（已脱敏）；
fixtures/doc_tool_call.jsonl 按官方文档手写，见 fixtures/README.md。
"""

import json
import unittest
from pathlib import Path

from .provider import BYPASS_FLAG, SANDBOX_CHOICES, SERVICE_NAME, CodexProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RECORDED_THREAD_ID = "01a254cd-a5f9-7313-94c8-2dc17659bbc6"
AUTH_ERROR = (
    'unexpected status 401 Unauthorized: {"code":"INVALID_API_KEY","message":"Invalid API key"}, '
    "url: https://api.example.invalid/v1/responses, request id: <REDACTED_REQUEST_ID>"
)


def _request(**overrides):
    request = {
        "prompt": "只回复 OK",
        "executable": "codex",
        "model": "",
        "native_session_id": "",
        "extra_args": [],
        "options": {},
    }
    request.update(overrides)
    return request


def _parse_lines(lines):
    provider = CodexProvider()
    state = provider.create_parse_state()
    events = []
    for line in lines:
        events.extend(provider.parse_stdout_line(line, state))
    return events, state


def _parse_fixture(name):
    return _parse_lines((FIXTURES / name).read_text(encoding="utf-8").splitlines())


def _of(events, event_type):
    return [event for event in events if event["type"] == event_type]


class MetadataTests(unittest.TestCase):
    def test_service_name(self):
        self.assertEqual(SERVICE_NAME, "ai.provider.codex")

    def test_metadata_fields(self):
        metadata = CodexProvider().get_metadata()
        self.assertEqual(metadata["provider"], "codex")
        self.assertEqual(metadata["default_executable"], "codex")
        self.assertTrue(metadata["supports_native_session"])
        self.assertTrue(metadata["supports_model_override"])
        self.assertEqual(metadata["secret_env_keys"], ["OPENAI_API_KEY", "CODEX_API_KEY"])
        credential_types = {field["key"]: field["type"] for field in metadata["credential_fields"]}
        self.assertEqual(
            credential_types,
            {
                "OPENAI_API_KEY": "secret",
                "CODEX_API_KEY": "secret",
                "OPENAI_BASE_URL": "url",
            },
        )
        fields = {field["key"]: field for field in metadata["option_fields"]}
        self.assertEqual(fields["sandbox"]["type"], "select")
        self.assertEqual(fields["sandbox"]["default"], "workspace-write")
        self.assertEqual(fields["sandbox"]["dangerous_values"], ["danger-full-access"])
        self.assertEqual([choice["value"] for choice in fields["sandbox"]["choices"]], list(SANDBOX_CHOICES))
        self.assertEqual(fields["full_auto"]["type"], "bool")
        self.assertIs(fields["full_auto"]["default"], False)
        self.assertIs(fields["full_auto"]["dangerous"], True)

    def test_metadata_is_a_copy(self):
        provider = CodexProvider()
        provider.get_metadata()["option_fields"].clear()
        self.assertEqual(len(provider.get_metadata()["option_fields"]), 2)

    def test_version_command(self):
        self.assertEqual(CodexProvider().build_version_command("codex"), ["codex", "--version"])

    def test_option_scope_and_presets(self):
        provider = CodexProvider()
        metadata = provider.get_metadata()
        self.assertEqual({f["key"]: f["scope"] for f in metadata["option_fields"]}, {"sandbox": "runtime", "full_auto": "runtime"})
        self.assertEqual(metadata["supported_presets"], {"execution_mode": ["read_only", "workspace_edit", "auto"]})
        self.assertEqual(provider.resolve_presets({"execution_mode": "read_only"}), {"sandbox": "read-only", "full_auto": False})
        self.assertEqual(provider.resolve_presets({"execution_mode": "workspace_edit"}), {"sandbox": "workspace-write", "full_auto": False})
        self.assertEqual(provider.resolve_presets({"execution_mode": "auto"}), {"full_auto": True})


class BuildCommandTests(unittest.TestCase):
    def test_first_turn(self):
        command = CodexProvider().build_command(_request())
        self.assertEqual(
            command["argv"],
            ["codex", "exec", "--json", "--skip-git-repo-check", "-s", "workspace-write", "-"],
        )
        self.assertEqual(command["stdin"], "只回复 OK")

    def test_prompt_never_in_argv(self):
        command = CodexProvider().build_command(_request(prompt="-m 不是参数"))
        self.assertNotIn("-m 不是参数", command["argv"])
        self.assertEqual(command["argv"][-1], "-")
        self.assertEqual(command["stdin"], "-m 不是参数")

    def test_resume_puts_options_before_subcommand(self):
        command = CodexProvider().build_command(
            _request(
                executable="/usr/local/bin/codex",
                model="gpt-6.2-sol",
                native_session_id=RECORDED_THREAD_ID,
                extra_args=["-c", "model_reasoning_effort=\"high\""],
                options={"sandbox": "read-only"},
            )
        )
        self.assertEqual(
            command["argv"],
            [
                "/usr/local/bin/codex", "exec", "--json", "--skip-git-repo-check",
                "-m", "gpt-6.2-sol", "-s", "read-only",
                "-c", "model_reasoning_effort=\"high\"",
                "resume", RECORDED_THREAD_ID, "-",
            ],
        )

    def test_dangerous_sandbox(self):
        command = CodexProvider().build_command(_request(options={"sandbox": "danger-full-access"}))
        self.assertIn("danger-full-access", command["argv"])

    def test_full_auto_uses_bypass_flag_instead_of_sandbox(self):
        command = CodexProvider().build_command(_request(options={"full_auto": True, "sandbox": "read-only"}))
        self.assertIn(BYPASS_FLAG, command["argv"])
        self.assertNotIn("-s", command["argv"])
        self.assertNotIn("--full-auto", command["argv"])
        resumed = CodexProvider().build_command(_request(native_session_id="t-1", options={"full_auto": True}))
        self.assertLess(resumed["argv"].index(BYPASS_FLAG), resumed["argv"].index("resume"))

    def test_full_auto_false_keeps_sandbox(self):
        command = CodexProvider().build_command(_request(options={"full_auto": False}))
        self.assertNotIn(BYPASS_FLAG, command["argv"])

    def test_invalid_options_rejected(self):
        provider = CodexProvider()
        with self.assertRaises(ValueError):
            provider.build_command(_request(options={"sandbox": "none"}))
        with self.assertRaises(ValueError):
            provider.build_command(_request(extra_args="--oss"))


class FixtureParseTests(unittest.TestCase):
    def test_recorded_first_turn_auth_error(self):
        events, state = _parse_fixture("first_turn_auth_error.jsonl")
        self.assertEqual(events[0], {"type": "session", "native_session_id": RECORDED_THREAD_ID})
        # Reconnecting 重试和非致命 error 条目不产生事件；最终的 error 与 turn.failed 只报一次。
        self.assertEqual(_of(events, "error"), [{"type": "error", "message": AUTH_ERROR}])
        self.assertEqual(len(events), 2)
        self.assertEqual(len(state["warnings"]), 1)
        self.assertEqual(CodexProvider().finalize(1, "", state), [])

    def test_recorded_resume_reports_same_thread(self):
        events, _ = _parse_fixture("resume_auth_error.jsonl")
        self.assertEqual(_of(events, "session"), [{"type": "session", "native_session_id": RECORDED_THREAD_ID}])
        self.assertEqual(len(_of(events, "error")), 1)

    def test_documented_tool_call_flow(self):
        events, _ = _parse_fixture("doc_tool_call.jsonl")
        self.assertEqual(_of(events, "session")[0]["native_session_id"], "0199a213-81c0-7800-8aa1-bbab2a035a53")
        self.assertEqual(_of(events, "thought"), [{"type": "thought", "text": "**Listing files**\n\nRun ls to inspect the repository."}])
        self.assertEqual(
            _of(events, "tool_call"),
            [
                {"type": "tool_call", "id": "item_1", "name": "command_execution", "input": {"command": "bash -lc ls"}},
                {"type": "tool_call", "id": "item_2", "name": "mcp__docs__search", "input": {"query": "sdk"}},
            ],
        )
        self.assertEqual(
            _of(events, "tool_result"),
            [
                {"type": "tool_result", "id": "item_1", "output": "docs\nexamples\nsdk\n", "is_error": False},
                {"type": "tool_result", "id": "item_2", "output": "sdk/README.md", "is_error": False},
            ],
        )
        self.assertEqual(_of(events, "delta"), [{"type": "delta", "text": "Repo contains docs, sdk, and examples directories."}])
        self.assertEqual(_of(events, "message"), [{"type": "message", "text": "Repo contains docs, sdk, and examples directories."}])
        self.assertEqual(
            _of(events, "usage"),
            [{"type": "usage", "input_tokens": 24763, "output_tokens": 122, "cache_read_tokens": 24448}],
        )
        self.assertEqual(_of(events, "error"), [])


class LineParseTests(unittest.TestCase):
    def test_unparseable_lines_return_empty(self):
        provider = CodexProvider()
        state = provider.create_parse_state()
        for line in [
            "",
            "not json",
            "{broken",
            "[]",
            "null",
            '{"type": "turn.started"}',
            '{"type": "item.completed", "item": "oops"}',
            '{"type": "item.completed", "item": {"id": "x", "type": "todo_list", "items": []}}',
            '{"type": "item.updated", "item": {"id": "x", "type": "todo_list", "items": []}}',
            '{"type": "unknown.event"}',
            '{"type": "error", "message": ""}',
        ]:
            self.assertEqual(provider.parse_stdout_line(line, state), [], line)
        self.assertEqual(provider.parse_stdout_line(None, state), [])

    def test_multiple_agent_messages(self):
        events, _ = _parse_lines([
            json.dumps({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "先看一下。"}}),
            json.dumps({"type": "item.completed", "item": {"id": "b", "type": "agent_message", "text": "完成。"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "cached_input_tokens": 0, "output_tokens": 2}}),
        ])
        self.assertEqual("".join(event["text"] for event in _of(events, "delta")), "先看一下。\n\n完成。")
        self.assertEqual(_of(events, "message"), [{"type": "message", "text": "完成。"}])

    def test_failed_command_and_file_change(self):
        events, _ = _parse_lines([
            json.dumps({"type": "item.completed", "item": {
                "id": "c1", "type": "command_execution", "command": "false",
                "aggregated_output": "boom", "exit_code": 1, "status": "failed",
            }}),
            json.dumps({"type": "item.completed", "item": {
                "id": "f1", "type": "file_change", "status": "completed",
                "changes": [{"path": "a.txt", "kind": "add"}, {"path": "b.txt", "kind": "update"}],
            }}),
            json.dumps({"type": "item.completed", "item": {
                "id": "m1", "type": "mcp_tool_call", "server": "s", "tool": "t", "arguments": {},
                "result": None, "error": {"message": "server down"}, "status": "failed",
            }}),
        ])
        self.assertEqual([event["name"] for event in _of(events, "tool_call")], ["command_execution", "file_change", "mcp__s__t"])
        results = _of(events, "tool_result")
        self.assertEqual(results[0], {"type": "tool_result", "id": "c1", "output": "boom", "is_error": True})
        self.assertEqual(results[1], {"type": "tool_result", "id": "f1", "output": "add a.txt\nupdate b.txt", "is_error": False})
        self.assertEqual(results[2], {"type": "tool_result", "id": "m1", "output": "server down", "is_error": True})

    def test_declined_command_is_error(self):
        events, _ = _parse_lines([json.dumps({"type": "item.completed", "item": {
            "id": "c2", "type": "command_execution", "command": "rm -rf build",
            "aggregated_output": "", "exit_code": None, "status": "declined",
        }})])
        self.assertTrue(_of(events, "tool_result")[0]["is_error"])

    def test_fatal_error_without_turn_failed(self):
        events, state = _parse_lines([json.dumps({"type": "error", "message": "config.toml 无法解析"})])
        self.assertEqual(events, [{"type": "error", "message": "config.toml 无法解析"}])
        self.assertTrue(state["error_emitted"])

    def test_turn_failed_without_message(self):
        events, _ = _parse_lines([json.dumps({"type": "turn.failed", "error": {}})])
        self.assertEqual(events[0]["type"], "error")
        self.assertTrue(events[0]["message"])


class FinalizeTests(unittest.TestCase):
    def test_success_returns_nothing(self):
        provider = CodexProvider()
        self.assertEqual(provider.finalize(0, "Warning: something", provider.create_parse_state()), [])

    def test_non_zero_exit_uses_stderr_tail(self):
        provider = CodexProvider()
        events = provider.finalize(2, "y" * 4000 + "error: unexpected argument '--foo' found", provider.create_parse_state())
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["message"].endswith("error: unexpected argument '--foo' found"))
        self.assertLessEqual(len(events[0]["message"]), 2000)

    def test_non_zero_exit_falls_back_to_last_stdout_error(self):
        provider = CodexProvider()
        state = provider.create_parse_state()
        provider.parse_stdout_line(json.dumps({"type": "error", "message": "Reconnecting... 1/5 (timeout)"}), state)
        events = provider.finalize(1, "", state)
        self.assertEqual(events, [{"type": "error", "message": "Reconnecting... 1/5 (timeout)"}])

    def test_non_zero_exit_without_any_output(self):
        provider = CodexProvider()
        events = provider.finalize(9, "", provider.create_parse_state())
        self.assertIn("9", events[0]["message"])


    def test_dynamic_mcp_uses_env_var_without_leaking_token_in_argv(self):
        provider = CodexProvider()
        self.assertTrue(provider.get_metadata()["supports_dynamic_mcp"])
        command = provider.build_command(
            {
                "prompt": "hi",
                "mcp_servers": [
                    {
                        "name": "gat",
                        "transport": "http",
                        "url": "http://backend:8000/api/plugins/autotest/devices/3/mcp/",
                        "headers": {"Authorization": "Bearer secret-lease"},
                    }
                ],
            }
        )
        self.assertNotIn("secret-lease", " ".join(command["argv"]))
        self.assertEqual(command["env"]["TN_MCP_TOKEN_0"], "secret-lease")
        self.assertIn('mcp_servers.gat.bearer_token_env_var="TN_MCP_TOKEN_0"', command["argv"])


class ListModelsTests(unittest.TestCase):
    def test_list_models_queries_openai_compatible_endpoint(self):
        from unittest.mock import patch

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "data": [
                        {"id": "gpt-5.3-codex"},
                        {"id": "gpt-5.2-codex"},
                        {"id": "gpt-5.3-codex"},
                    ]
                }).encode("utf-8")

        captured = {}

        def fake_urlopen(request, timeout=None):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            return FakeResponse()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            models = CodexProvider().list_models({
                "env": {
                    "CODEX_API_KEY": "sk-codex",
                    "OPENAI_BASE_URL": "https://openai-proxy.example.com",
                },
            })
        self.assertEqual(models, ["gpt-5.3-codex", "gpt-5.2-codex"])
        self.assertEqual(captured["url"], "https://openai-proxy.example.com/v1/models")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer sk-codex")

    def test_list_models_raises_without_api_key(self):
        with self.assertRaises(ValueError):
            CodexProvider().list_models({"env": {}})

    def test_build_list_models_http_request_and_parse_response(self):
        provider = CodexProvider()
        spec = provider.build_list_models_http_request({
            "OPENAI_API_KEY": "sk-openai",
            "OPENAI_BASE_URL": "https://openai-proxy.example.com",
        })
        self.assertEqual(spec["url"], "https://openai-proxy.example.com/v1/models")
        self.assertEqual(spec["headers"]["Authorization"], "Bearer sk-openai")
        models = provider.parse_models_http_response(
            json.dumps({"data": [{"id": "gpt-5.3-codex"}, {"id": "gpt-5.2-codex"}]})
        )
        self.assertEqual(models, ["gpt-5.3-codex", "gpt-5.2-codex"])
        self.assertEqual(provider.parse_models_http_response("not-json"), [])


class AuthTests(unittest.TestCase):
    def test_auth_commands_and_parsers(self):
        provider = CodexProvider()
        self.assertEqual(
            provider.build_auth_login_command("codex"),
            {"argv": ["codex", "login", "--device-auth"], "use_pty": True, "flow": "device_code"},
        )
        self.assertEqual(provider.build_auth_status_command("codex"), ["codex", "login", "status"])
        self.assertEqual(provider.build_auth_logout_command("codex"), ["codex", "logout"])
        parsed = provider.parse_auth_output(
            "1. Open this link:\n   https://auth.openai.com/codex/device\n2. Enter this code\n   0ZYU-FP2K7\n"
        )
        self.assertEqual(parsed["auth_url"], "https://auth.openai.com/codex/device")
        self.assertEqual(parsed["user_code"], "0ZYU-FP2K7")
        status = provider.parse_auth_status(0, "", "Logged in using ChatGPT")
        self.assertTrue(status["logged_in"])
        self.assertEqual(status["auth_method"], "browser_oauth")


class ModuleProviderTests(unittest.TestCase):
    def test_set_module_version_and_after_save(self):
        import importlib
        import sys
        import types
        from unittest import mock

        stored = {}

        class FakeRecord:
            def __init__(self, config):
                self.config = config

        class FakeManager:
            def filter(self, plugin_id):
                record = FakeRecord(dict(stored[plugin_id])) if plugin_id in stored else None
                return mock.Mock(first=lambda: record)

            def update_or_create(self, plugin_id, defaults):
                stored[plugin_id] = dict(defaults["config"])
                return FakeRecord(dict(stored[plugin_id])), True

        fake_models = types.ModuleType("plugin_system.models")
        fake_models.PluginGlobalConfig = types.SimpleNamespace(objects=FakeManager())
        fake_modules = mock.Mock()
        fake_modules.list_agents.return_value = [
            {"id": 1, "status": "ONLINE", "features": ["ai"]},
            {"id": 2, "status": "OFFLINE", "features": ["ai"]},
        ]
        fake_services = types.ModuleType("plugin_system.sdk.services")
        fake_services.get_service = lambda name: fake_modules if name == "client_agent.modules" else None

        patches = {
            "plugin_system.models": fake_models,
            "plugin_system.sdk.services": fake_services,
        }
        stubbed_base = "plugin_system.base" not in sys.modules
        if stubbed_base:
            class FakeHandler:
                def normalize_config(self, value):
                    return dict(value)

            fake_base = types.ModuleType("plugin_system.base")
            fake_base.PluginGlobalConfigHandler = FakeHandler
            fake_base.TaskNexusPlugin = object
            patches["plugin_system"] = types.ModuleType("plugin_system")
            patches["plugin_system.base"] = fake_base
            patches["plugin_system.sdk"] = types.ModuleType("plugin_system.sdk")

        module_name = f"{__package__}.plugin"
        try:
            with mock.patch.dict(sys.modules, patches):
                plugin_module = importlib.import_module(module_name)
                provider = plugin_module.CodexModuleProvider()
                self.assertEqual(provider.set_module_version(plugin_module.MODULE_ID, "1.2.3"), "1.2.3")
                self.assertEqual(stored[plugin_module.PLUGIN_ID], {"cli_version": "1.2.3"})
                self.assertEqual(plugin_module.load_cli_version(), "1.2.3")
                fake_modules.list_agents.assert_called_once_with(feature="ai")
                fake_modules.trigger_sync.assert_called_once_with(1)

                fake_modules.trigger_sync.reset_mock()
                self.assertEqual(provider.set_module_version(plugin_module.MODULE_ID, ""), "")
                self.assertEqual(stored[plugin_module.PLUGIN_ID], {"cli_version": ""})
                fake_modules.trigger_sync.assert_called_once_with(1)

                with self.assertRaises(ValueError):
                    provider.set_module_version("ai.unknown", "1.2.3")
                with self.assertRaises(ValueError):
                    provider.set_module_version(plugin_module.MODULE_ID, "bad version!")
        finally:
            if stubbed_base:
                sys.modules.pop(module_name, None)


if __name__ == "__main__":
    unittest.main()
